import frappe
from frappe import _
from frappe.utils import cint
import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
import os
import uuid
from datetime import datetime
from io import BytesIO
import unicodedata
import re


_MAX_S3_UPLOAD_SIZE = 200 * 1024 * 1024  # 200MB
_S3_TRANSFER_CONFIG = TransferConfig(
    multipart_threshold=16 * 1024 * 1024,  # 16MB
    multipart_chunksize=8 * 1024 * 1024,   # 8MB
    max_concurrency=4,
    use_threads=True,
)


def _upload_bytes_to_s3(content, filename, content_type, s3_config):
    """Upload raw bytes to S3 using parallel TransferConfig with automatic abort on error."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    if not content:
        frappe.throw(f"Nội dung tệp {filename} rỗng — không thể tải lên.")

    file_size = len(content)
    if file_size > _MAX_S3_UPLOAD_SIZE:
        frappe.throw("Tệp tải lên vượt quá giới hạn 200MB. Vui lòng chọn tệp nhỏ hơn.")

    s3_client = get_s3_client(s3_config)
    s3_key = generate_s3_key(filename)
    original_name = normalize_filename(filename)

    try:
        s3_client.upload_fileobj(
            BytesIO(content),
            s3_config["s3_bucket"],
            s3_key,
            ExtraArgs={
                "ContentType": content_type or "application/octet-stream",
                "Metadata": {
                    "original_filename": original_name,
                    "uploaded_by": frappe.session.user,
                },
            },
            Config=_S3_TRANSFER_CONFIG,
        )
    except Exception as e:
        frappe.logger().exception("S3 upload failed for %s", filename)
        frappe.throw(f"Tải lên thất bại cho {filename}: {str(e)}")

    return f"s3://{s3_config['s3_bucket']}/{s3_key}"


def write_file_to_s3(file_doc_or_fname, content=None, content_type=None, is_private=1):
    """
    Trình xử lý tệp lưu trữ lên S3 cho Frappe, thay thế cơ chế ghi tệp mặc định.
    Hỗ trợ cả 2 chữ ký hook:
    - File.save_file_content(): write_file_to_s3(file_doc)
    - file_manager.save_file(): write_file_to_s3(fname, content, content_type=..., is_private=...)
    """
    s3_config = get_s3_config()

    # Signature from frappe.utils.file_manager.save_file()
    if isinstance(file_doc_or_fname, str):
        fname = file_doc_or_fname
        if not s3_config:
            from frappe.utils.file_manager import save_file_on_filesystem

            return save_file_on_filesystem(
                fname, content, content_type=content_type, is_private=is_private
            )
        file_url = _upload_bytes_to_s3(content, fname, content_type, s3_config)
        return {"file_name": fname, "file_url": file_url}

    # Signature from File.save_file_content()
    file_doc = file_doc_or_fname
    if not s3_config:
        return file_doc.save_file_on_filesystem()

    try:
        file_doc.check_content()
        file_doc.file_url = _upload_bytes_to_s3(
            file_doc._content,
            file_doc.file_name,
            file_doc.content_type,
            s3_config,
        )
        file_doc.is_private = 1

        return {
            "file_name": file_doc.file_name,
            "file_url": file_doc.file_url,
            "attached_to_doctype": file_doc.attached_to_doctype,
            "attached_to_name": file_doc.attached_to_name,
            "attached_to_field": file_doc.attached_to_field,
        }
    except Exception:
        frappe.logger().exception("S3 upload failed")
        raise


def normalize_filename(filename):
    # Loại bỏ dấu, chỉ giữ ASCII an toàn
    nfkd_form = unicodedata.normalize('NFKD', filename)
    only_ascii = nfkd_form.encode('ASCII', 'ignore').decode('ASCII')
    safe = re.sub(r'[^\w\s.-]', '', only_ascii).strip()
    return safe

def upload_small_file_to_s3(file_doc, s3_client, s3_config, s3_key):
    if not file_doc._content or len(file_doc._content) == 0:
        frappe.throw(f"Nội dung tệp {file_doc.file_name} rỗng — không thể tải lên.")

    try:
        original_name = normalize_filename(file_doc.file_name)

        s3_client.upload_fileobj(
            BytesIO(file_doc._content),
            s3_config['s3_bucket'],
            s3_key,
            ExtraArgs={
                'ContentType': file_doc.content_type or 'application/octet-stream',
                'Metadata': {
                    'original_filename': original_name,
                    'uploaded_by': frappe.session.user
                },
            }
        )
    except Exception as e:
        frappe.logger().error(f"Upload failed for {file_doc.file_name}: {str(e)}")
        frappe.throw(f"Tải lên thất bại cho {file_doc.file_name}: {str(e)}")

    # Không dùng presigned URL nữa — chỉ lưu dạng S3 URL
    file_doc.file_url = f"s3://{s3_config['s3_bucket']}/{s3_key}"
    file_doc.is_private = 1

    # Ensure attachment fields are preserved
    return {
        "file_name": file_doc.file_name,
        "file_url": file_doc.file_url,
        "attached_to_doctype": file_doc.attached_to_doctype,
        "attached_to_name": file_doc.attached_to_name,
        "attached_to_field": file_doc.attached_to_field
    }


def upload_large_file_to_s3(file_doc, s3_client, s3_config, s3_key):
    """Upload các tệp lớn (>50MB) bằng cách sử dụng multipart upload"""
    if not file_doc._content or len(file_doc._content) == 0:
        frappe.throw(f"Nội dung tệp {file_doc.file_name} rỗng — không thể tải lên.")

    upload_id = None
    try:
        # Bắt đầu multipart upload
        response = s3_client.create_multipart_upload(
            Bucket=s3_config['s3_bucket'],
            Key=s3_key,
            ContentType=file_doc.content_type or 'application/octet-stream',
            Metadata={
                'original_filename': normalize_filename(file_doc.file_name),
                'uploaded_by': frappe.session.user
            }
        )
        upload_id = response['UploadId']
        parts = []
        chunk_size = 5 * 1024 * 1024  # 5MB
        content = file_doc._content

        # Upload từng phần
        for i, chunk_start in enumerate(range(0, len(content), chunk_size)):
            chunk_end = min(chunk_start + chunk_size, len(content))
            chunk_data = content[chunk_start:chunk_end]

            try:
                part_response = s3_client.upload_part(
                    Bucket=s3_config['s3_bucket'],
                    Key=s3_key,
                    PartNumber=i + 1,
                    UploadId=upload_id,
                    Body=chunk_data
                )

                parts.append({
                    'ETag': part_response['ETag'],
                    'PartNumber': i + 1
                })

                # Ghi log tiến độ mỗi 5 phần
                if i % 5 == 0:
                    progress = (chunk_end / len(content)) * 100
                    frappe.logger().info(f"Upload progress for {file_doc.file_name}: {progress:.1f}%")

            except Exception as part_error:
                frappe.logger().error(f"Upload part {i+1} failed: {str(part_error)}")
                raise part_error

        # Hoàn tất upload
        s3_client.complete_multipart_upload(
            Bucket=s3_config['s3_bucket'],
            Key=s3_key,
            UploadId=upload_id,
            MultipartUpload={'Parts': parts}
        )

        # Gán s3:// URL để dùng qua API trung gian
        file_doc.file_url = f"s3://{s3_config['s3_bucket']}/{s3_key}"
        file_doc.is_private = 1

        frappe.logger().info(f"Large file {file_doc.file_name} uploaded to S3 successfully: {file_doc.file_url}")

        return {
            "file_name": file_doc.file_name,
            "file_url": file_doc.file_url,
            "attached_to_doctype": file_doc.attached_to_doctype,
            "attached_to_name": file_doc.attached_to_name,
            "attached_to_field": file_doc.attached_to_field
        }

    except Exception as e:
        # Huỷ multipart upload nếu có lỗi
        try:
            if upload_id is not None:
                s3_client.abort_multipart_upload(
                    Bucket=s3_config['s3_bucket'],
                    Key=s3_key,
                    UploadId=upload_id
                )
            frappe.logger().warning(f"Aborted multipart upload for {file_doc.file_name}")
        except Exception as abort_error:
            frappe.logger().error(f"Abort multipart upload failed: {str(abort_error)}")
        frappe.logger().error(f"Upload failed for {file_doc.file_name}: {str(e)}")
        frappe.throw(f"Tải lên thất bại cho {file_doc.file_name}: {str(e)}")


@frappe.whitelist()
def get_temp_s3_link(file_name: str, expiration: int = 600):
    """Create a short-lived URL only for a File readable by the current user."""
    if not file_name:
        frappe.throw(_("Missing file name"))
    if file_name.startswith("s3://"):
        from frappe.core.doctype.file.utils import find_file_by_url

        file_doc = find_file_by_url(file_name)
        if not file_doc:
            frappe.throw(_("File not accessible"), frappe.PermissionError)
    else:
        file_doc = frappe.get_doc("File", file_name)
        if not file_doc.is_downloadable():
            frappe.throw(_("File not accessible"), frappe.PermissionError)

    bucket, key, config = get_site_s3_location(file_doc.file_url)
    expiration = max(1, min(cint(expiration) or 600, 600))
    try:
        return get_s3_client(config).generate_presigned_url(
            ClientMethod="get_object",
            Params={"Bucket": bucket, "Key": key},
            ExpiresIn=expiration,
        )
    except Exception:
        frappe.logger().exception("S3 presign failed")
        frappe.throw(_("Cannot generate a temporary file link"))


def extract_bucket_and_key(s3_url):
    """Parse an S3 URL without changing the stored object key."""
    if isinstance(s3_url, str) and s3_url.startswith("s3://"):
        bucket, sep, key = s3_url[5:].partition("/")
        if bucket and sep and key and "\x00" not in key and ".." not in key.split("/"):
            return bucket, key
    frappe.throw(_("Invalid S3 file URL"))


def get_site_s3_location(s3_url):
    bucket, key = extract_bucket_and_key(s3_url)
    config = get_s3_config()
    if not config:
        frappe.throw(_("S3 configuration not found"))
    # Shared/cloud credentials must never grant access across sites.
    if bucket != config["s3_bucket"]:
        frappe.throw(_("S3 file is outside this site's bucket"), frappe.PermissionError)
    return bucket, key, config


def get_s3_client(config):
    cfg_kwargs = {"retries": {"max_attempts": 3, "mode": "standard"}}
    if config.get("aws_s3_endpoint_url"):
        cfg_kwargs["s3"] = {"addressing_style": "path"}
    if config.get("aws_signature_version"):
        cfg_kwargs["signature_version"] = config["aws_signature_version"]
    return boto3.client(
        "s3",
        aws_access_key_id=config["aws_access_key_id"],
        aws_secret_access_key=config["aws_secret_access_key"],
        endpoint_url=config.get("aws_s3_endpoint_url"),
        region_name=config.get("aws_default_region", "ap-southeast-1"),
        config=Config(**cfg_kwargs),
    )


def delete_file_from_s3(file_doc, only_thumbnail=False):
    """Delete the selected object(s) without affecting other references or local files."""
    from frappe.core.doctype.file.utils import delete_file

    urls = [file_doc.thumbnail_url] if only_thumbnail else [file_doc.file_url, file_doc.thumbnail_url]
    for url in dict.fromkeys(urls):
        if not url:
            continue
        if not url.startswith("s3://"):
            if url.startswith(("/files/", "/private/files/")):
                delete_file(url)
            continue
        # A single object can be referenced by other File records.
        if frappe.db.exists("File", {"name": ("!=", file_doc.name), "file_url": url}):
            continue
        if frappe.db.exists("File", {"name": ("!=", file_doc.name), "thumbnail_url": url}):
            continue
        bucket, key, config = get_site_s3_location(url)
        # Defer irreversible storage deletion until after the database commits.
        def delete_object(bucket=bucket, key=key, config=config):
            try:
                get_s3_client(config).delete_object(Bucket=bucket, Key=key)
            except Exception:
                frappe.logger().exception("S3 delete failed after commit")
        frappe.db.after_commit.add(delete_object)


def get_s3_config():
    """Nhận cấu hình S3 từ site_config"""
    conf = frappe.local.conf

    required_keys = ['s3_bucket', 'aws_access_key_id', 'aws_secret_access_key']

    # Kiểm tra xem tất cả cấu hình S3 cần thiết có tồn tại không
    if not all(conf.get(key) for key in required_keys):
        return None

    return {
        's3_bucket': conf.get('s3_bucket'),
        'aws_access_key_id': conf.get('aws_access_key_id'),
        'aws_secret_access_key': conf.get('aws_secret_access_key'),
        'aws_s3_endpoint_url': conf.get('aws_s3_endpoint_url'),
        'aws_default_region': conf.get('aws_default_region', 'ap-southeast-1'),
        'aws_signature_version': conf.get('aws_signature_version'),
    }


def generate_s3_key(filename):
    # Tạo cấu trúc thư mục: year/month/uuid_filename
    now = datetime.now()
    folder = f"{now.year}/{now.month:02d}"

    # Thêm UUID vào tên tệp để tránh conflicts
    name, ext = os.path.splitext(filename)
    unique_filename = f"{uuid.uuid4().hex[:8]}_{name}{ext}"

    return f"{folder}/{unique_filename}"


def extract_s3_key_from_url(file_url, bucket_name):
    """Extract S3 key from S3 URL"""
    try:
        if f"{bucket_name}.s3.amazonaws.com" in file_url:
            return file_url.split(f"{bucket_name}.s3.amazonaws.com/")[1]
        elif f"s3.amazonaws.com/{bucket_name}" in file_url:
            return file_url.split(f"s3.amazonaws.com/{bucket_name}/")[1]
        else:
            parts = file_url.split(f"/{bucket_name}/")
            if len(parts) > 1:
                return parts[1]
    except:
        pass
    return None


@frappe.whitelist()
def test_s3_connection():
    frappe.only_for("System Manager")
    config = get_s3_config()
    if not config:
        return {"status": "error", "message": "S3 config not found"}
    try:
        get_s3_client(config).head_bucket(Bucket=config["s3_bucket"])
        return {
            "status": "success",
            "message": "S3 connection successful",
            "buckets": [config["s3_bucket"]],
            "target_bucket": config["s3_bucket"],
        }
    except Exception:
        frappe.logger().exception("S3 connection failed")
        return {"status": "error", "message": "S3 connection failed"}
