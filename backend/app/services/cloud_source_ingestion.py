"""Public, no-login Google Drive and SharePoint folder ingestion.

Only anonymous/Anyone links are supported. No OAuth, cookies copied from a browser,
Microsoft/Google account, API key, or access-control bypass is used.
"""
from __future__ import annotations

import http.cookiejar
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".mts", ".ts", ".webm"}
DOCUMENT_EXTENSIONS = {".docx", ".xlsx", ".xls", ".csv", ".txt", ".pdf", ".pptx", ".json"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
SUPPORTED_EXTENSIONS = VIDEO_EXTENSIONS | DOCUMENT_EXTENSIONS | IMAGE_EXTENSIONS
MAX_FILE_BYTES = 20 * 1024 * 1024 * 1024
MAX_TOTAL_IMPORT_BYTES = 200 * 1024 * 1024 * 1024


def _is_public_ip(host: str) -> bool:
    try:
        records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Host cloud tidak dapat di-resolve: {host}") from exc
    if not records:
        return False
    for row in records:
        ip = ipaddress.ip_address(row[4][0].split("%", 1)[0])
        if not ip.is_global:
            return False
    return True


def classify_cloud_url(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Gunakan URL HTTPS publik Google Drive atau SharePoint.")
    host = parsed.hostname.casefold().rstrip(".")
    if host in {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}:
        provider = "google_drive"
    elif (host == "1drv.ms" or host == "onedrive.live.com" or host.endswith(".sharepoint.com")
          or host.endswith(".sharepoint-df.com") or host.endswith(".1drv.com")):
        provider = "sharepoint"
    else:
        raise ValueError("Host tidak didukung. Tempel link Google Drive atau SharePoint/OneDrive.")
    if not _is_public_ip(host):
        raise ValueError("Host cloud tidak mengarah ke alamat IP publik.")
    return provider


def safe_relative_path(value: str) -> Path:
    raw = str(value or "").replace("\\", "/")
    parts = []
    for part in PurePosixPath(raw).parts:
        if part in {"", ".", "/"}:
            continue
        if part == ".." or ":" in part:
            raise ValueError("Path cloud tidak aman.")
        cleaned = re.sub(r'[<>:"|?*\x00-\x1f]', "_", part).strip(" .")
        if not cleaned:
            cleaned = "file"
        reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
        if cleaned.split(".", 1)[0].upper() in reserved:
            cleaned = "_" + cleaned
        parts.append(cleaned[:150])
    if not parts:
        raise ValueError("Nama file cloud kosong.")
    return Path(*parts)


def _ensure_gdown():
    if importlib.util.find_spec("gdown") is None:
        result = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "gdown>=5.2,<6"],
                                capture_output=True, text=True, timeout=900, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"Pemasangan gdown gagal: {(result.stderr or result.stdout)[-1000:]}")
    import gdown
    return gdown


class _SafeMicrosoftRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not PublicSharePointClient._allowed_microsoft_host(host) or not _is_public_ip(host):
            raise HTTPError(newurl, code, "Blocked unsafe SharePoint redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class PublicSharePointClient:
    """Access only SharePoint/OneDrive public Anyone links; no user auth."""
    USER_AGENT = "DroneVideoPlatform-PublicCloudImport/1.0"
    RETRY_CODES = {429, 500, 502, 503, 504}

    def __init__(self, timeout: int = 90):
        self.timeout = timeout
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()), _SafeMicrosoftRedirect())

    @staticmethod
    def _allowed_microsoft_host(host: str) -> bool:
        host = (host or "").casefold().rstrip(".")
        return (host == "1drv.ms" or host == "onedrive.live.com" or host.endswith(".sharepoint.com")
                or host.endswith(".sharepoint-df.com") or host.endswith(".1drv.com"))

    def open(self, url: str, accept: str = "application/json, text/html;q=0.9, */*;q=0.8",
             headers: dict[str, str] | None = None):
        parsed = urlparse(url)
        if parsed.scheme != "https" or not self._allowed_microsoft_host(parsed.hostname or ""):
            raise ValueError("SharePoint mengarahkan ke host di luar domain Microsoft yang diizinkan.")
        if not _is_public_ip(parsed.hostname or ""):
            raise ValueError("Alamat host SharePoint bukan IP publik.")
        request_headers = {"User-Agent": self.USER_AGENT, "Accept": accept}
        request_headers.update({str(k): str(v) for k, v in (headers or {}).items()})
        request = Request(url, headers=request_headers)
        for attempt in range(4):
            try:
                response = self.opener.open(request, timeout=self.timeout)
                final_host = urlparse(response.geturl()).hostname or ""
                if not self._allowed_microsoft_host(final_host) or not _is_public_ip(final_host):
                    response.close()
                    raise ValueError("Redirect SharePoint menuju host yang tidak diizinkan.")
                return response
            except HTTPError as exc:
                if exc.code not in self.RETRY_CODES or attempt == 3:
                    raise
            except URLError:
                if attempt == 3:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError("SharePoint tidak dapat diakses setelah retry.")

    def _json(self, url: str) -> dict:
        with self.open(url) as response:
            return json.loads(response.read())

    def public_folder_metadata(self, share_url: str) -> tuple[str, str, str]:
        with self.open(share_url, "text/html, */*;q=0.8") as response:
            page = response.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
            final_url = response.geturl()

        def field(name: str) -> str:
            found = re.search(r'"' + re.escape(name) + r'":"([^\"]+)"', page)
            if not found:
                raise RuntimeError("SharePoint tidak memberikan token folder publik. Pastikan link memakai Anyone with the link.")
            return found.group(1).replace(r"\u002f", "/").replace(r"\/", "/")

        item_path = unquote(parse_qs(urlparse(final_url).query).get("id", [""])[0])
        library_path = field("listUrl")
        if not item_path.startswith(library_path.rstrip("/") + "/"):
            raise RuntimeError("Link SharePoint bukan folder publik yang dapat diindeks tanpa login.")
        return field(".driveUrl"), field(".driveAccessToken"), item_path[len(library_path.rstrip("/")) + 1:]

    def list_files(self, share_url: str, max_files: int = 1000) -> dict[str, dict[str, Any]]:
        drive, token, folder = self.public_folder_metadata(share_url)
        # A public share URL may point to one file or a folder. Resolve the item
        # first, then enumerate children only when it is a folder.
        item_url = f"{drive}/root:/{quote(folder, safe='/')}?{token}"
        item_meta = self._json(item_url)
        if "file" in item_meta:
            name = str(item_meta.get("name") or Path(folder).name)
            download_url = item_meta.get("@content.downloadUrlNoAuth") or item_meta.get("@content.downloadUrl")
            if not download_url:
                raise RuntimeError("SharePoint tidak memberikan URL unduh anonim untuk file ini.")
            return {name: {"url": download_url, "size": int(item_meta.get("size") or 0),
                           "etag": item_meta.get("eTag") or "", "modified": item_meta.get("lastModifiedDateTime") or ""}}
        if "folder" not in item_meta:
            raise RuntimeError("Link SharePoint tidak menunjuk file/folder publik yang dapat dibaca.")
        pending = [("", f"{drive}/root:/{quote(folder, safe='/')}:/children?{token}")]
        found: dict[str, dict[str, Any]] = {}
        visited = set()
        while pending:
            parent, endpoint = pending.pop()
            if endpoint in visited:
                continue
            visited.add(endpoint)
            data = self._json(endpoint)
            for item in data.get("value", []):
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                relative = f"{parent}/{name}" if parent else name
                if "folder" in item:
                    pending.append((relative, f"{drive}/items/{item['id']}/children?{token}"))
                elif "file" in item:
                    download_url = item.get("@content.downloadUrlNoAuth") or item.get("@content.downloadUrl")
                    if download_url:
                        found[relative] = {"url": download_url, "size": int(item.get("size") or 0),
                                           "etag": item.get("eTag") or "", "modified": item.get("lastModifiedDateTime") or ""}
                        if len(found) > max_files:
                            raise RuntimeError(f"Folder berisi lebih dari {max_files} file; pecah folder menjadi beberapa bagian.")
            if data.get("@odata.nextLink"):
                pending.append((parent, data["@odata.nextLink"]))
        return found

    def download(self, url: str, target: Path, max_bytes: int = MAX_FILE_BYTES, *,
                 expected_size: int | None = None, etag: str | None = None,
                 modified: str | None = None) -> int:
        """Download a public SharePoint file with validated HTTP Range resume.

        The transfer stays in ``<target>.part`` until its final size has been
        checked. Network exceptions deliberately leave that partial file and its
        sidecar intact for the next attempt.
        """
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        sidecar = part.with_name(part.name + ".meta.json")
        expected_size = int(expected_size) if expected_size not in (None, "") else None
        if expected_size is not None and (expected_size < 0 or expected_size > max_bytes):
            raise RuntimeError("Ukuran file melebihi batas unduhan per file.")
        if target.is_file():
            actual = target.stat().st_size
            if expected_size is None or actual == expected_size:
                return actual
            raise RuntimeError("File tujuan yang sudah terpublikasi memiliki ukuran berbeda; file dipertahankan tanpa ditimpa.")
        if part.is_symlink() or (part.exists() and not part.is_file()):
            raise RuntimeError("File parsial SharePoint bukan file biasa; transfer dihentikan.")

        parsed_download_url = urlparse(url)
        # SharePoint's @content.downloadUrl is often signed with a short-lived
        # query token. Exclude that token from the persisted identity so a fresh
        # URL for the same path can continue a transfer; source ETag/modified/size
        # still have to match before any byte-range append is allowed.
        stable_download_identity = f"{parsed_download_url.scheme}://{parsed_download_url.netloc}{parsed_download_url.path}"
        source_identity = {
            "schema_version": 1,
            "url_sha256": hashlib.sha256(stable_download_identity.encode("utf-8")).hexdigest(),
            "expected_size": expected_size,
            "source_etag": str(etag or ""),
            "source_modified": str(modified or ""),
        }
        previous: dict[str, Any] = {}
        try:
            loaded = json.loads(sidecar.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except (OSError, ValueError, TypeError):
            previous = {}
        same_source = all(previous.get(key) == value for key, value in source_identity.items())
        offset = part.stat().st_size if part.is_file() else 0
        if expected_size is not None and offset > expected_size:
            offset = 0
        if offset > max_bytes:
            offset = 0
        can_resume = bool(offset and same_source and
                          (previous.get("http_etag") or previous.get("http_last_modified")))
        request_headers: dict[str, str] = {}
        if can_resume:
            request_headers["Range"] = f"bytes={offset}-"
            validator = previous.get("http_etag") or previous.get("http_last_modified")
            if validator:
                request_headers["If-Range"] = str(validator)

        # Persist the source identity before transfer. If the connection fails
        # before any response, the next attempt will safely restart unless it has
        # a response validator proving that resume is safe.
        def save_sidecar(values: dict[str, Any]) -> None:
            temporary = sidecar.with_name(sidecar.name + ".tmp")
            temporary.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, sidecar)

        current_meta = {**source_identity,
                        "http_etag": previous.get("http_etag") if can_resume else None,
                        "http_last_modified": previous.get("http_last_modified") if can_resume else None,
                        "updated_at": time.time()}
        save_sidecar(current_meta)

        try:
            response = self.open(url, "*/*", headers=request_headers)
        except HTTPError as exc:
            if (exc.code == 416 and can_resume and expected_size is not None
                    and part.is_file() and part.stat().st_size == expected_size and same_source):
                os.replace(part, target)
                sidecar.unlink(missing_ok=True)
                return expected_size
            raise
        status = int(getattr(response, "status", None) or response.getcode() or 200)
        response_headers = response.headers
        response_etag = str(response_headers.get("ETag") or "")
        response_modified = str(response_headers.get("Last-Modified") or "")
        response_length = response_headers.get("Content-Length")
        content_range = str(response_headers.get("Content-Range") or "")
        write_offset = 0
        mode = "wb"
        response_total: int | None = None

        if can_resume and status == 206:
            match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.I)
            validator_changed = bool(
                (previous.get("http_etag") and response_etag and previous["http_etag"] != response_etag)
                or (previous.get("http_last_modified") and response_modified
                    and previous["http_last_modified"] != response_modified)
            )
            if not match or int(match.group(1)) != offset or validator_changed:
                response.close()
                # A stale/invalid range response is never appended. Restart once
                # from byte zero and publish only after a complete size check.
                response = self.open(url, "*/*")
                status = int(getattr(response, "status", None) or response.getcode() or 200)
                response_headers = response.headers
                response_etag = str(response_headers.get("ETag") or "")
                response_modified = str(response_headers.get("Last-Modified") or "")
                response_length = response_headers.get("Content-Length")
                content_range = str(response_headers.get("Content-Range") or "")
                if status not in (200, 206):
                    response.close()
                    raise RuntimeError(f"SharePoint mengembalikan HTTP {status} saat mengulang transfer dari awal.")
                if status == 206:
                    restarted_range = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.I)
                    if not restarted_range or int(restarted_range.group(1)) != 0:
                        response.close()
                        raise RuntimeError("SharePoint mengirim Content-Range tidak valid saat restart penuh.")
                    response_total = int(restarted_range.group(3)) if restarted_range.group(3) != "*" else None
            else:
                write_offset = offset
                mode = "ab"
                response_total = int(match.group(3)) if match.group(3) != "*" else None
        elif status == 206:
            match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.I)
            if not match or int(match.group(1)) != 0:
                response.close()
                raise RuntimeError("SharePoint mengirim Content-Range yang tidak valid untuk unduhan baru.")
            response_total = int(match.group(3)) if match.group(3) != "*" else None
        elif status != 200:
            response.close()
            raise RuntimeError(f"SharePoint mengembalikan HTTP {status} saat mengunduh file.")

        if response_total is None and response_length not in (None, ""):
            try:
                response_total = write_offset + int(response_length)
            except (TypeError, ValueError):
                response_total = None
        if expected_size is not None and response_total is not None and response_total != expected_size:
            response.close()
            raise RuntimeError(f"Ukuran sumber berubah: metadata={expected_size}, respons={response_total}; file parsial dipertahankan.")
        if response_total is not None and response_total > max_bytes:
            response.close()
            raise RuntimeError("Ukuran file melebihi batas unduhan per file.")

        current_meta.update({"http_etag": response_etag or current_meta.get("http_etag"),
                             "http_last_modified": response_modified or current_meta.get("http_last_modified"),
                             "updated_at": time.time()})
        save_sidecar(current_meta)
        total = write_offset
        try:
            with response:
                with part.open(mode) as output:
                    try:
                        while True:
                            chunk = response.read(1024 * 1024)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > max_bytes or (expected_size is not None and total > expected_size):
                                raise RuntimeError("Ukuran file melebihi batas unduhan per file; file parsial dipertahankan.")
                            output.write(chunk)
                    finally:
                        output.flush()
                        os.fsync(output.fileno())
        except Exception:
            # Keep .part and its validator sidecar. A subsequent invocation can
            # resume only if the same source identity and HTTP validator remain.
            raise

        actual = part.stat().st_size
        required_size = expected_size if expected_size is not None else response_total
        if required_size is not None and actual != required_size:
            raise RuntimeError(f"Unduhan belum lengkap: diterima {actual} dari {required_size} byte; file parsial dipertahankan.")
        if actual <= 0:
            raise RuntimeError("SharePoint mengirim file kosong; file parsial dipertahankan.")
        os.replace(part, target)
        sidecar.unlink(missing_ok=True)
        return actual


def download_cloud_folder(url: str, destination: Path, *, max_files: int = 1000,
                          max_total_bytes: int = MAX_TOTAL_IMPORT_BYTES,
                          progress=None) -> dict[str, Any]:
    provider = classify_cloud_url(url)
    max_total_bytes = max(20 * 1024**3, min(int(max_total_bytes), MAX_TOTAL_IMPORT_BYTES))
    destination.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    if provider == "google_drive":
        gdown = _ensure_gdown()
        parsed = urlparse(url)
        if "/folders/" in parsed.path:
            listing = gdown.download_folder(url=url, output=str(destination), quiet=True,
                                            use_cookies=False, remaining_ok=True, skip_download=True)
            if not listing:
                raise RuntimeError("Folder Google Drive kosong, tidak publik, atau struktur folder tidak dapat dibaca.")
            if len(listing) > max_files:
                raise RuntimeError(f"Folder berisi {len(listing)} file; batas aman {max_files} file per impor.")
            selected = []
            for item in listing:
                rel = getattr(item, "path", None) or getattr(item, "name", None) or ""
                safe_rel = safe_relative_path(rel)
                ext = safe_rel.suffix.lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    continue
                size = int(getattr(item, "size", 0) or 0)
                selected.append((item, safe_rel, size))
            estimated = sum(row[2] for row in selected)
            if estimated and estimated > max_total_bytes:
                raise RuntimeError("Ukuran total folder melebihi batas impor yang ditentukan.")
            actual_total = 0
            for index, (item, rel, size) in enumerate(selected, 1):
                target = destination / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file():
                    actual_existing = target.stat().st_size
                    if size and actual_existing != size:
                        raise RuntimeError(f"File Google Drive {rel} sudah ada tetapi ukurannya tidak cocok; file dipertahankan dan tidak ditimpa.")
                else:
                    mime = str(getattr(item, "type", "") or "")
                    export_format = {"application/vnd.google-apps.document": "docx",
                                     "application/vnd.google-apps.spreadsheet": "xlsx",
                                     "application/vnd.google-apps.presentation": "pptx"}.get(mime)
                    downloaded = gdown.download(id=str(item.id), output=str(target), quiet=True,
                                                use_cookies=False, resume=True, format=export_format)
                    if not downloaded or not target.is_file():
                        raise RuntimeError(f"Unduhan Google Drive gagal untuk {rel}.")
                actual = target.stat().st_size
                actual_total += actual
                if actual > MAX_FILE_BYTES or actual_total > max_total_bytes:
                    target.unlink(missing_ok=True)
                    raise RuntimeError(f"Batas ukuran file/total terlampaui saat mengunduh {rel}.")
                rows.append({"relative_path": rel.as_posix(), "path": str(target), "size": actual})
                if progress:
                    progress(index, len(selected), f"Mengunduh Google Drive: {rel.as_posix()}")
        else:
            file_id = None
            match = re.search(r"/d/([A-Za-z0-9_-]+)", parsed.path)
            if match:
                file_id = match.group(1)
            if not file_id:
                file_id = parse_qs(parsed.query).get("id", [None])[0]
            if not file_id:
                raise RuntimeError("Link Google Drive harus berupa link file atau folder yang dapat dibagikan.")
            path_lower = parsed.path.casefold()
            export_format = "docx" if "/document/d/" in path_lower else "xlsx" if "/spreadsheets/d/" in path_lower else "pptx" if "/presentation/d/" in path_lower else None
            downloaded = gdown.download(url=url, output=str(destination) + os.sep, quiet=True,
                                        use_cookies=False, fuzzy=True, resume=True, format=export_format)
            if not downloaded or not Path(downloaded).is_file():
                raise RuntimeError("File Google Drive tidak dapat diunduh. Pastikan link dapat dibuka oleh siapa saja yang memiliki link.")
            target = Path(downloaded)
            target.resolve().relative_to(destination.resolve())
            actual = target.stat().st_size
            if actual > MAX_FILE_BYTES or actual > max_total_bytes:
                target.unlink(missing_ok=True)
                raise RuntimeError("Ukuran file Google Drive melebihi batas impor.")
            rows.append({"relative_path": target.relative_to(destination).as_posix(), "path": str(target), "size": actual})
    else:
        client = PublicSharePointClient()
        listing = client.list_files(url, max_files=max_files)
        selected = []
        for relative, item in listing.items():
            rel = safe_relative_path(relative)
            if rel.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            size = int(item.get("size") or 0)
            if size > MAX_FILE_BYTES:
                raise RuntimeError(f"File {relative} melebihi batas ukuran per file.")
            selected.append((relative, item, rel))
        estimated = sum(int(item.get("size") or 0) for _, item, _ in selected)
        if estimated and estimated > max_total_bytes:
            raise RuntimeError("Ukuran total folder melebihi batas impor yang ditentukan.")
        actual_total = 0
        for index, (relative, item, rel) in enumerate(selected, 1):
            target = destination / rel
            actual = client.download(item["url"], target,
                                     expected_size=size if size > 0 else None,
                                     etag=item.get("etag"), modified=item.get("modified"))
            actual_total += actual
            if actual_total > max_total_bytes:
                target.unlink(missing_ok=True)
                raise RuntimeError("Ukuran total unduhan aktual melewati batas impor.")
            rows.append({"relative_path": rel.as_posix(), "path": str(target), "size": actual,
                         "etag": item.get("etag"), "modified": item.get("modified")})
            if progress:
                progress(index, len(selected), f"Mengunduh SharePoint: {rel.as_posix()}")
    total = sum(int(row.get("size") or 0) for row in rows)
    if total > max_total_bytes:
        raise RuntimeError("Ukuran total unduhan aktual melewati batas impor.")
    return {"provider": provider, "files": rows, "file_count": len(rows), "total_bytes": total}
