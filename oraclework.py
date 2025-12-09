#!/usr/bin/env python3
"""
oci_gui_uploader.py

A simple Tkinter GUI wrapper around the OCI directory upload script.

Features:
- Select OCI config file (or use default ~/.oci/config) & profile
- Enter Namespace, Compartment OCID, Bucket name
- Pick a local source directory (folder chooser)
- Optional: prefix inside bucket, create PAR for a selected uploaded file, PAR expiry days, storage tier
- Start/Stop upload (upload runs in background thread)
- Progress log and file-level progress bar

Usage: run `python oci_gui_uploader.py` in a venv with the required packages installed:

pip install oci python-dateutil tenacity

Note: For large files the simple put_object approach is used. For multipart/resumable uploads, extend the code.

"""

import os
import threading
import time
from datetime import datetime, timedelta
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import traceback

import oci
from oci.exceptions import ServiceError
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# ---------- OCI helpers (lightweight, reused) ----------


def load_oci_config(path=None, profile='DEFAULT'):
    if path:
        return oci.config.from_file(path, profile)
    return oci.config.from_file(profile_name=profile)


def get_object_storage_client(config):
    return oci.object_storage.ObjectStorageClient(config)


def ensure_bucket(object_client, namespace, bucket_name, compartment_id, storage_tier=None):
    try:
        resp = object_client.get_bucket(namespace, bucket_name)
        return resp.data
    except ServiceError as e:
        if e.status == 404:
            details = oci.object_storage.models.CreateBucketDetails(
                name=bucket_name,
                compartment_id=compartment_id,
            )
            if storage_tier:
                details.storage_tier = storage_tier
            bucket = object_client.create_bucket(namespace, details).data
            return bucket
        else:
            raise


@retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, min=2, max=30),
       retry=retry_if_exception_type(Exception))
def put_object_with_retries(object_client, namespace, bucket_name, object_name, file_path):
    file_size = os.path.getsize(file_path)
    with open(file_path, 'rb') as fh:
        resp = object_client.put_object(
            namespace_name=namespace,
            bucket_name=bucket_name,
            object_name=object_name,
            put_object_body=fh
        )
    return resp


def create_preauthenticated_request(object_client, namespace, bucket_name, name, object_name=None, expiry_days=7):
    expire_time = datetime.utcnow() + timedelta(days=expiry_days)
    details = oci.object_storage.models.CreatePreauthenticatedRequestDetails(
        name=name,
        time_expires=expire_time,
        access_type="ObjectRead" if object_name else "AnyObjectRead"
    )
    if object_name:
        details.object_name = object_name
    resp = object_client.create_preauthenticated_request(
        namespace, bucket_name, details)
    return resp.data

# ---------- GUI Application ----------


class OCIUploaderApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("OCI Directory Uploader")
        self.geometry("820x620")
        self.resizable(False, False)

        self.create_widgets()
        self.upload_thread = None
        self.stop_requested = False

    def create_widgets(self):
        frm = ttk.Frame(self, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        # Config row
        row = 0
        ttk.Label(frm, text="OCI Config File:").grid(
            row=row, column=0, sticky=tk.W)
        self.config_entry = ttk.Entry(frm, width=60)
        self.config_entry.grid(row=row, column=1, columnspan=3, sticky=tk.W)
        ttk.Button(frm, text="Browse", command=self.browse_config).grid(
            row=row, column=4, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="Profile:").grid(row=row, column=0, sticky=tk.W)
        self.profile_entry = ttk.Entry(frm, width=20)
        self.profile_entry.insert(0, "DEFAULT")
        self.profile_entry.grid(row=row, column=1, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="Namespace:").grid(row=row, column=0, sticky=tk.W)
        self.namespace_entry = ttk.Entry(frm, width=40)
        self.namespace_entry.grid(row=row, column=1, sticky=tk.W)

        ttk.Label(frm, text="Compartment OCID:").grid(
            row=row, column=2, sticky=tk.W)
        self.compartment_entry = ttk.Entry(frm, width=40)
        self.compartment_entry.grid(row=row, column=3, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="Bucket name:").grid(
            row=row, column=0, sticky=tk.W)
        self.bucket_entry = ttk.Entry(frm, width=40)
        self.bucket_entry.grid(row=row, column=1, sticky=tk.W)

        ttk.Label(frm, text="Storage tier:").grid(
            row=row, column=2, sticky=tk.W)
        self.storage_tier = tk.StringVar(value="Standard")
        ttk.Combobox(frm, textvariable=self.storage_tier, values=[
                     "Standard", "Archive"], width=12).grid(row=row, column=3, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="Source directory:").grid(
            row=row, column=0, sticky=tk.W)
        self.source_entry = ttk.Entry(frm, width=60)
        self.source_entry.grid(row=row, column=1, columnspan=3, sticky=tk.W)
        ttk.Button(frm, text="Browse", command=self.browse_source).grid(
            row=row, column=4, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="Prefix (optional):").grid(
            row=row, column=0, sticky=tk.W)
        self.prefix_entry = ttk.Entry(frm, width=40)
        self.prefix_entry.grid(row=row, column=1, sticky=tk.W)

        ttk.Label(frm, text="Create PAR for file (optional):").grid(
            row=row, column=2, sticky=tk.W)
        self.create_par_entry = ttk.Entry(frm, width=30)
        self.create_par_entry.grid(row=row, column=3, sticky=tk.W)

        row += 1
        ttk.Label(frm, text="PAR expiry days:").grid(
            row=row, column=0, sticky=tk.W)
        self.par_days_spin = ttk.Spinbox(frm, from_=1, to=365, width=8)
        self.par_days_spin.set(3)
        self.par_days_spin.grid(row=row, column=1, sticky=tk.W)

        # Buttons
        row += 1
        self.start_btn = ttk.Button(
            frm, text="Start Upload", command=self.start_upload)
        self.start_btn.grid(row=row, column=1, sticky=tk.W, pady=(8, 8))
        self.stop_btn = ttk.Button(
            frm, text="Stop", command=self.request_stop, state=tk.DISABLED)
        self.stop_btn.grid(row=row, column=2, sticky=tk.W, pady=(8, 8))

        # Progress area
        row += 1
        ttk.Label(frm, text="Progress Log:").grid(
            row=row, column=0, sticky=tk.W, pady=(6, 0))
        self.log_text = tk.Text(frm, width=98, height=20,
                                state=tk.DISABLED, wrap=tk.NONE)
        self.log_text.grid(row=row+1, column=0, columnspan=5, pady=(0, 8))

        # Scrollbars
        ysb = ttk.Scrollbar(frm, orient='vertical',
                            command=self.log_text.yview)
        self.log_text['yscrollcommand'] = ysb.set
        ysb.grid(row=row+1, column=5, sticky='ns')

        # Bottom progress
        row += 3
        ttk.Label(frm, text="File progress:").grid(
            row=row, column=0, sticky=tk.W)
        self.file_progress = ttk.Progressbar(frm, length=500)
        self.file_progress.grid(row=row, column=1, columnspan=3, sticky=tk.W)

    # ---------- UI helpers ----------
    def browse_config(self):
        path = filedialog.askopenfilename(title="Select OCI config file", filetypes=[
                                          ("OCI config", "*config*"), ("All files", "*.*")])
        if path:
            self.config_entry.delete(0, tk.END)
            self.config_entry.insert(0, path)

    def browse_source(self):
        path = filedialog.askdirectory(title="Select source directory")
        if path:
            self.source_entry.delete(0, tk.END)
            self.source_entry.insert(0, path)

    def log(self, message, err=False):
        self.log_text.configure(state=tk.NORMAL)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log_text.insert(tk.END, f"[{ts}] {message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)
        if err:
            print(message)

    def set_file_progress(self, value, maximum=None):
        try:
            if maximum:
                self.file_progress.configure(maximum=maximum)
            self.file_progress['value'] = value
            self.update_idletasks()
        except Exception:
            pass

    def request_stop(self):
        self.stop_requested = True
        self.log("Stop requested by user. Finishing current file then stopping...")

    # ---------- Upload logic (runs in background thread) ----------
    def start_upload(self):
        # Validate inputs
        namespace = self.namespace_entry.get().strip()
        compartment = self.compartment_entry.get().strip()
        bucket = self.bucket_entry.get().strip()
        source = self.source_entry.get().strip()
        profile = self.profile_entry.get().strip() or 'DEFAULT'
        config_path = self.config_entry.get().strip() or None

        if not (namespace and compartment and bucket and source):
            messagebox.showerror(
                "Missing parameters", "Please provide Namespace, Compartment OCID, Bucket and Source directory.")
            return
        if not os.path.isdir(source):
            messagebox.showerror(
                "Invalid source", "Source directory does not exist or is not a directory.")
            return

        # Disable start button, enable stop
        self.start_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.stop_requested = False

        # Start thread
        args = {
            'config_path': config_path,
            'profile': profile,
            'namespace': namespace,
            'compartment': compartment,
            'bucket': bucket,
            'source': source,
            'prefix': self.prefix_entry.get().strip() or None,
            'create_par': self.create_par_entry.get().strip() or None,
            'par_days': int(self.par_days_spin.get()),
            'storage_tier': self.storage_tier.get() or None
        }
        self.upload_thread = threading.Thread(
            target=self.upload_worker, args=(args,))
        self.upload_thread.daemon = True
        self.upload_thread.start()

    def upload_worker(self, args):
        try:
            config = load_oci_config(args['config_path'], args['profile'])
            obj_client = get_object_storage_client(config)
            self.log(f"Loaded OCI config (profile={args['profile']}).")

            # Ensure bucket
            self.log(f"Ensuring bucket '{args['bucket']}' exists...")
            ensure_bucket(obj_client, args['namespace'], args['bucket'],
                          args['compartment'], storage_tier=args['storage_tier'])
            self.log(f"Bucket ready: {args['bucket']}")

            # Iterate files and upload
            base = os.path.abspath(args['source'])
            total_files = 0
            for root, dirs, files in os.walk(base):
                for f in files:
                    total_files += 1

            uploaded = 0
            failed = 0
            for root, dirs, files in os.walk(base):
                for fname in files:
                    if self.stop_requested:
                        raise KeyboardInterrupt("User requested stop")
                    abspath = os.path.join(root, fname)
                    rel = os.path.relpath(abspath, base).replace("\\", "/")
                    object_name = f"{args['prefix'].rstrip('/')}/{rel}" if args['prefix'] else rel
                    self.log(f"Uploading: {rel}")

                    try:
                        # Show file-level progress using chunked reads
                        size = os.path.getsize(abspath)
                        self.set_file_progress(0, maximum=size)
                        with open(abspath, 'rb') as fh:
                            # We'll wrap the file object to update progress
                            class ProgressFile:
                                def __init__(self, fh, report_cb):
                                    self.fh = fh
                                    self.report_cb = report_cb

                                def read(self, n=-1):
                                    chunk = self.fh.read(n)
                                    if chunk:
                                        self.report_cb(len(chunk))
                                    return chunk

                                def __getattr__(self, name):
                                    return getattr(self.fh, name)

                            bytes_sent = 0

                            def report_cb(n):
                                nonlocal bytes_sent
                                bytes_sent += n
                                self.set_file_progress(bytes_sent)

                            pf = ProgressFile(fh, report_cb)
                            # OCI SDK accepts file-like object; put_object will read it
                            obj_client.put_object(
                                namespace_name=args['namespace'], bucket_name=args['bucket'], object_name=object_name, put_object_body=pf)

                        uploaded += 1
                        self.log(f"Uploaded: {rel} ({size} bytes)")
                    except Exception as e:
                        failed += 1
                        self.log(f"Failed to upload {rel}: {e}", err=True)
                        traceback.print_exc()

            # Optionally create PAR
            if args['create_par']:
                obj_rel = args['create_par'].replace("\\", "/")
                object_name = f"{args['prefix'].rstrip('/')}/{obj_rel}" if args['prefix'] else obj_rel
                try:
                    par = create_preauthenticated_request(
                        obj_client, args['namespace'], args['bucket'], name=f"share-{int(time.time())}", object_name=object_name, expiry_days=args['par_days'])
                    access_uri = par.access_uri if hasattr(
                        par, 'access_uri') else None
                    if access_uri:
                        region = config.get('region')
                        base_url = f"https://objectstorage.{region}.oraclecloud.com"
                        share_url = base_url + access_uri
                        self.log(f"PAR created: {share_url}")
                    else:
                        self.log(f"PAR created (details): {par}")
                except Exception as e:
                    self.log(f"Failed to create PAR: {e}", err=True)

            self.log(f"Upload finished. Success: {uploaded}, Failed: {failed}")
        except KeyboardInterrupt:
            self.log("Upload stopped by user.")
        except Exception as e:
            self.log(f"Fatal error: {e}", err=True)
            traceback.print_exc()
        finally:
            self.set_file_progress(0, maximum=1)
            self.start_btn.config(state=tk.NORMAL)
            self.stop_btn.config(state=tk.DISABLED)
            self.stop_requested = False


if __name__ == '__main__':
    app = OCIUploaderApp()
    app.mainloop()
