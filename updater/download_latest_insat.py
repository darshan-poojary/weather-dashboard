import os
import re
import time
import requests
from pathlib import Path, PureWindowsPath
from dotenv import load_dotenv

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

ROOT_DIR = Path(__file__).resolve().parent.parent

# Local development credentials are loaded from .env.local.
# On GitHub Actions, repository secrets are supplied as environment variables.
# Existing environment variables take precedence over .env.local values.
load_dotenv(ROOT_DIR / ".env.local")

DOWNLOAD_FOLDER = ROOT_DIR / "h5-data"
DOWNLOAD_FOLDER.mkdir(parents=True, exist_ok=True)

DATASET_ID = "3SIMG_L1B_STD"

DOWNLOAD_TOKEN_URL = "https://mosdac.gov.in/download_api/gettoken"
DATASETS_URL = "https://mosdac.gov.in/apios/datasets.json"
DOWNLOAD_URL = "https://mosdac.gov.in/download_api/download"

CHUNK_SIZE = 1024 * 1024  # 1 MB; no fixed maximum file size
MAX_RETRIES = 15          # Set to None to retry indefinitely
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 300


# --------------------------------------------------
# HELPERS
# --------------------------------------------------

def _validate_filename(filename: str) -> str:
    """Accept only a plain HDF5 filename, never a path supplied by the API."""
    if not isinstance(filename, (str, os.PathLike)):
        raise ValueError("Invalid INSAT filename")

    name = os.fspath(filename)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid INSAT filename")

    # Check both POSIX and Windows separators regardless of runner OS.
    if (
        name in {".", ".."}
        or "/" in name
        or "\\" in name
        or Path(name).name != name
        or PureWindowsPath(name).name != name
        or Path(name).suffix.lower() != ".h5"
    ):
        raise ValueError("Invalid INSAT filename; expected a plain .h5 filename")

    return name


def _get_response_header(response, header_name):
    """Return a real string header value; ignore unset mock/header values."""
    response_headers = getattr(response, "headers", {})
    getter = getattr(response_headers, "get", None)
    if not callable(getter):
        return None

    value = getter(header_name)
    return value if isinstance(value, str) else None


def _retry_limit_reached(attempt: int) -> bool:
    return MAX_RETRIES is not None and attempt >= MAX_RETRIES


# --------------------------------------------------
# LOGIN
# --------------------------------------------------

def fetch_access_token(session, username, password) -> str:
    response = session.post(
        DOWNLOAD_TOKEN_URL,
        json={"username": username, "password": password},
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    response.raise_for_status()

    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Access token not received from MOSDAC")

    return token


# --------------------------------------------------
# FIND LATEST DATASET
# --------------------------------------------------

def find_latest_dataset(session):
    response = session.get(
        DATASETS_URL,
        params={"datasetId": DATASET_ID, "count": 1},
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    response.raise_for_status()

    entries = response.json().get("entries") or []
    if not entries:
        raise RuntimeError("No INSAT files found")

    latest = entries[0]
    return latest["id"], latest["identifier"]


# --------------------------------------------------
# DOWNLOAD WITH RESUME AND RETRIES
# --------------------------------------------------

def download_file(
    session,
    access_token,
    file_id,
    filename,
    username=None,
    password=None,
) -> Path:
    """Stream a MOSDAC HDF5 file, resuming partial transfers when supported.

    An incomplete transfer is kept as <filename>.part. The final .h5 file is
    replaced only after the transfer completes and its size is verified when
    the server provides a total size.
    """
    safe_filename = _validate_filename(filename)

    output_folder = DOWNLOAD_FOLDER.resolve()
    output_file = (DOWNLOAD_FOLDER / safe_filename).resolve()
    if output_file.parent != output_folder:
        raise ValueError("Invalid INSAT output path")

    partial_file = output_file.with_name(output_file.name + ".part")
    attempt = 0
    token_refreshes = 0

    while True:
        attempt += 1
        existing_size = partial_file.stat().st_size if partial_file.exists() else 0

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept-Encoding": "identity",
        }
        if existing_size > 0:
            headers["Range"] = f"bytes={existing_size}-"

        print("\n--------------------------------")
        print(f"Download attempt: {attempt}")
        print(f"Already downloaded: {existing_size:,} bytes")
        print("--------------------------------")

        try:
            with session.get(
                DOWNLOAD_URL,
                headers=headers,
                params={"id": file_id},
                stream=True,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            ) as response:
                status_code = getattr(response, "status_code", None)

                # requests.Response always has an integer status. This fallback
                # also lets lightweight MagicMock-based unit tests model a 200
                # response without explicitly setting status_code.
                if not isinstance(status_code, int):
                    response.raise_for_status()
                    status_code = 200

                # Refresh an expired access token once, then retry the request.
                if status_code == 401:
                    if not username or not password:
                        response.raise_for_status()
                        raise requests.exceptions.HTTPError(
                            "MOSDAC authentication expired and credentials are unavailable",
                            response=response,
                        )
                    if token_refreshes >= 2:
                        response.raise_for_status()
                        raise requests.exceptions.HTTPError(
                            "MOSDAC authentication failed after token refresh",
                            response=response,
                        )

                    print("Token expired. Refreshing token...")
                    access_token = fetch_access_token(session, username, password)
                    token_refreshes += 1
                    continue

                # A 416 can mean that the partial file already has the full size.
                if status_code == 416:
                    content_range = _get_response_header(response, "Content-Range") or ""
                    match = re.fullmatch(r"bytes \*/(\d+)", content_range)

                    if match and existing_size == int(match.group(1)):
                        partial_file.replace(output_file)
                        print("File already completely downloaded!")
                        return output_file

                    # The partial file cannot be resumed at this offset. Delete
                    # only the temporary file and restart from byte zero.
                    if partial_file.exists():
                        partial_file.unlink()
                    if _retry_limit_reached(attempt):
                        raise RuntimeError("Download failed: server rejected the resume position")
                    print("Resume position rejected; restarting from byte zero.")
                    continue

                response.raise_for_status()

                if status_code == 206:
                    content_range = _get_response_header(response, "Content-Range") or ""
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", content_range)
                    if not match:
                        raise OSError("Invalid Content-Range returned by MOSDAC")

                    start_byte = int(match.group(1))
                    if start_byte != existing_size:
                        raise OSError("Resume position does not match server response")

                    total_size = int(match.group(3)) if match.group(3) != "*" else None
                    if total_size is None:
                        content_length = _get_response_header(response, "Content-Length")
                        if content_length and content_length.isdigit():
                            total_size = existing_size + int(content_length)

                    # Append only when there are already bytes to resume.
                    mode = "ab" if existing_size > 0 else "wb"

                elif status_code == 200:
                    # A 200 means the server sent the file from byte zero,
                    # even when the client had requested a Range.
                    if existing_size > 0:
                        print("Server does not support resume; restarting from byte zero.")

                    mode = "wb"
                    content_length = _get_response_header(response, "Content-Length")
                    total_size = int(content_length) if content_length and content_length.isdigit() else None

                else:
                    # Do not continue with an unknown HTTP response status.
                    raise requests.exceptions.HTTPError(
                        f"Unexpected HTTP status from MOSDAC: {status_code}",
                        response=response,
                    )

                downloaded = existing_size if mode == "ab" else 0
                last_reported = downloaded

                # Stream to disk in fixed-size chunks: memory use does not
                # increase with the total size of the HDF5 file.
                with open(partial_file, mode) as file_handle:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue

                        file_handle.write(chunk)
                        downloaded += len(chunk)

                        if downloaded - last_reported >= 50 * 1024 * 1024:
                            if total_size:
                                percentage = downloaded / total_size * 100
                                print(
                                    f"Downloaded: {downloaded:,} / "
                                    f"{total_size:,} bytes ({percentage:.1f}%)"
                                )
                            else:
                                print(f"Downloaded: {downloaded:,} bytes")
                            last_reported = downloaded

            actual_size = partial_file.stat().st_size
            if total_size is not None and actual_size != total_size:
                raise OSError(
                    f"Incomplete download: {actual_size:,} / {total_size:,} bytes"
                )

            # Atomic replacement keeps any previous complete .h5 file intact
            # until the new download is fully received and verified.
            partial_file.replace(output_file)

            print("\nDownload completed successfully!")
            print("File:", output_file)
            print(f"Size: {actual_size:,} bytes")
            return output_file

        except (requests.exceptions.RequestException, OSError) as error:
            print("\nDownload interrupted!")
            print("Reason:", error)

            if isinstance(error, requests.exceptions.HTTPError):
                response = error.response
                status = getattr(response, "status_code", None) if response is not None else None
                if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
                    raise

            if _retry_limit_reached(attempt):
                raise RuntimeError(
                    "Download failed after maximum retry attempts. "
                    f"Partial data is preserved at: {partial_file}"
                ) from error

            wait_time = min(2 ** min(attempt - 1, 6), 60)
            print(f"Retrying in {wait_time} seconds...")
            time.sleep(wait_time)


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():
    # Read credentials when main() runs, not at import time. This lets tests
    # reliably verify missing credentials and works with GitHub Actions secrets.
    username = os.environ.get("MOSDAC_USERNAME")
    password = os.environ.get("MOSDAC_PASSWORD")

    if not username or not password:
        raise RuntimeError(
            "Set MOSDAC_USERNAME and MOSDAC_PASSWORD "
            "in .env.local or as environment variables before running."
        )

    with requests.Session() as session:
        print("Logging in...")
        access_token = fetch_access_token(session, username, password)
        print("Login successful!")

        print("\nSearching latest INSAT dataset...")
        file_id, filename = find_latest_dataset(session)
        print("Latest file:", filename)

        print("\nStarting download...")
        output_path = download_file(
            session,
            access_token,
            file_id,
            filename,
            username=username,
            password=password,
        )

        print("\n--------------------------------")
        print("INSAT DOWNLOAD COMPLETED")
        print("Saved:", output_path)
        print("--------------------------------")


if __name__ == "__main__":
    main()
