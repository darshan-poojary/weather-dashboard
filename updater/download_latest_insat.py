import os
import re
import time
import requests
from pathlib import Path
from dotenv import load_dotenv
# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env.local")
DOWNLOAD_FOLDER = ROOT_DIR / "h5-data"
DOWNLOAD_FOLDER.mkdir(parents=True, exist_ok=True)

# Credentials must be provided through environment variables.
USERNAME = os.environ.get("MOSDAC_USERNAME")
PASSWORD = os.environ.get("MOSDAC_PASSWORD")

DATASET_ID = "3SIMG_L1B_STD"

DOWNLOAD_TOKEN_URL = "https://mosdac.gov.in/download_api/gettoken"
DATASETS_URL = "https://mosdac.gov.in/apios/datasets.json"
DOWNLOAD_URL = "https://mosdac.gov.in/download_api/download"

CHUNK_SIZE = 1024 * 1024  # 1 MB chunks

# 15 attempts. Set to None to retry indefinitely.
MAX_RETRIES = 15

CONNECT_TIMEOUT = 30
READ_TIMEOUT = 300


# --------------------------------------------------
# LOGIN
# --------------------------------------------------

def fetch_access_token(session, username, password):

    response = session.post(
        DOWNLOAD_TOKEN_URL,
        json={
            "username": username,
            "password": password
        },
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)
    )

    response.raise_for_status()

    data = response.json()
    token = data.get("access_token")

    if not token:
        raise RuntimeError("Access token not received from MOSDAC")

    return token


# --------------------------------------------------
# FIND LATEST DATASET
# --------------------------------------------------

def find_latest_dataset(session):

    response = session.get(
        DATASETS_URL,
        params={
            "datasetId": DATASET_ID,
            "count": 1
        },
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)
    )

    response.raise_for_status()

    data = response.json()
    entries = data.get("entries") or []

    if not entries:
        raise RuntimeError("No INSAT files found")

    latest = entries[0]

    return latest["id"], latest["identifier"]


# --------------------------------------------------
# DOWNLOAD WITH RESUME AND RETRIES
# --------------------------------------------------

def download_file(session, access_token, file_id, filename):

    output_file = DOWNLOAD_FOLDER / Path(filename).name

    # Temporary file used for incomplete downloads.
    partial_file = Path(str(output_file) + ".part")

    attempt = 0

    while True:

        attempt += 1

        # Check how many bytes are already downloaded.
        existing_size = (
            partial_file.stat().st_size
            if partial_file.exists()
            else 0
        )

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept-Encoding": "identity"
        }

        # Ask MOSDAC to resume from the existing byte position.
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
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)
            ) as response:

                # Refresh the token if authentication has expired.
                if response.status_code == 401:

                    print("Token expired. Refreshing token...")

                    access_token = fetch_access_token(
                        session,
                        USERNAME,
                        PASSWORD
                    )

                    continue

                # Handle a completed partial download.
                if response.status_code == 416:

                    content_range = response.headers.get(
                        "Content-Range", ""
                    )

                    match = re.fullmatch(
                        r"bytes \*/(\d+)",
                        content_range
                    )

                    if match and existing_size == int(match.group(1)):
                        partial_file.replace(output_file)

                        print("File already completely downloaded!")
                        return output_file

                    raise IOError(
                        "Server rejected the resume position."
                    )

                response.raise_for_status()

                # Determine whether the server accepted resume.
                if response.status_code == 206:

                    content_range = response.headers.get(
                        "Content-Range", ""
                    )

                    match = re.fullmatch(
                        r"bytes (\d+)-(\d+)/(\d+|\*)",
                        content_range
                    )

                    if not match:
                        raise IOError(
                            "Invalid Content-Range returned by server"
                        )

                    start_byte = int(match.group(1))

                    if start_byte != existing_size:
                        raise IOError(
                            "Resume position does not match server response"
                        )

                    total_size = (
                        int(match.group(3))
                        if match.group(3) != "*"
                        else None
                    )

                    mode = "ab"

                elif response.status_code == 200:

                    # Server ignored Range, so restart from byte zero.
                    if existing_size > 0:
                        print(
                            "Server does not support resume. "
                            "Restarting download from beginning."
                        )

                    mode = "wb"

                    content_length = response.headers.get(
                        "Content-Length"
                    )

                    total_size = (
                        int(content_length)
                        if content_length is not None
                        else None
                    )

                else:

                    response.raise_for_status()

                downloaded = (
                    existing_size if mode == "ab" else 0
                )

                last_reported = downloaded

                # Stream the file directly to disk.
                with open(partial_file, mode) as file:

                    for chunk in response.iter_content(
                        chunk_size=CHUNK_SIZE
                    ):

                        if chunk:

                            file.write(chunk)
                            downloaded += len(chunk)

                            # Display progress every 50 MB.
                            if downloaded - last_reported >= 50 * 1024 * 1024:

                                if total_size:
                                    percentage = (
                                        downloaded / total_size
                                    ) * 100

                                    print(
                                        f"Downloaded: "
                                        f"{downloaded:,} / "
                                        f"{total_size:,} bytes "
                                        f"({percentage:.1f}%)"
                                    )
                                else:
                                    print(
                                        f"Downloaded: {downloaded:,} bytes"
                                    )

                                last_reported = downloaded

            # Verify file size when the server provides it.
            actual_size = partial_file.stat().st_size

            if total_size is not None:

                if actual_size != total_size:
                    raise IOError(
                        f"Incomplete file: "
                        f"{actual_size:,} / {total_size:,} bytes"
                    )

            # Publish the file only after successful completion.
            partial_file.replace(output_file)

            print("\nDownload completed successfully!")
            print("File:", output_file)
            print(f"Size: {actual_size:,} bytes")

            return output_file

        except (requests.exceptions.RequestException, OSError) as error:

            print("\nDownload interrupted!")
            print("Reason:", error)

            # Do not endlessly retry permanent HTTP errors.
            if isinstance(error, requests.exceptions.HTTPError):

                status = (
                    error.response.status_code
                    if error.response is not None
                    else None
                )

                if status is not None and 400 <= status < 500:
                    if status not in (408, 429):
                        raise

            # Stop after the configured number of attempts.
            if MAX_RETRIES is not None and attempt >= MAX_RETRIES:

                raise RuntimeError(
                    "Download failed after maximum retry attempts. "
                    f"Partial data is preserved at: {partial_file}"
                ) from error

            wait_time = min(2 ** min(attempt - 1, 6), 60)

            print(
                f"Retrying in {wait_time} seconds..."
            )

            time.sleep(wait_time)


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():

    if not USERNAME or not PASSWORD:
        raise RuntimeError(
            "Set MOSDAC_USERNAME and MOSDAC_PASSWORD "
            "as environment variables before running."
        )

    with requests.Session() as session:

        print("Logging in...")

        access_token = fetch_access_token(
            session,
            USERNAME,
            PASSWORD
        )

        print("Login successful!")

        print("\nSearching latest INSAT dataset...")

        file_id, filename = find_latest_dataset(session)

        print("Latest file:", filename)

        print("\nStarting download...")

        output_path = download_file(
            session,
            access_token,
            file_id,
            filename
        )

        print("\n--------------------------------")
        print("INSAT DOWNLOAD COMPLETED")
        print("Saved:", output_path)
        print("--------------------------------")


if __name__ == "__main__":
    main()
