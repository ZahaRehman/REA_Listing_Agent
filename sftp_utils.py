import paramiko
import os
from constants import logging
from constants import SFTP_SERVER, SFTP_USERNAME, SFTP_PASSWORD
from datetime import datetime, timedelta
from datetime_utils import parse_iso_datetime


REMOTE_DIR = "/srv/sftp"
# Absolute path so downloads always land inside final_pipeline/sftp_download/
# regardless of where Jupyter/Python was launched from.
LOCAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sftp_download")


def connect_sftp(port=22):
    """
    Connect to the SFTP server and return the SFTP client.
    """
    try:
        transport = paramiko.Transport((SFTP_SERVER, port))
        transport.connect(username=SFTP_USERNAME, password=SFTP_PASSWORD)
        sftp = paramiko.SFTPClient.from_transport(transport)
        logging.info("SFTP connection established successfully.")
        return sftp, transport
    except paramiko.AuthenticationException:
        logging.error("SFTP Authentication failed. Check your credentials.")
        raise
    except paramiko.SSHException as e:
        logging.error(f"SFTP SSH error: {e}")
        raise
    except Exception as e:
        logging.error(f"Unexpected error while connecting to SFTP: {e}")
        raise
    
def get_latest_manual_upload_time(agency_id, db):
    """
    Get the latest created_at timestamp from the upload session table for a given agency.
    Only considers sessions that are genuinely pending (not yet processed or rejected),
    so that old processed manual uploads don't shadow newer SFTP files.
    """
    sessions = db.get_pending_manual_uploads(agency_id)
    if not sessions:
        return None

    # Only count sessions that haven't been fully processed yet.
    # 'processed' sessions are already done — including them causes old manual
    # uploads to permanently block SFTP downloads.
    active_sessions = [
        s for s in sessions
        if s.get("status") not in ("processed", "rejected")
    ]
    if not active_sessions:
        return None

    # Extract the latest 'created_at' timestamp (normalize fractional seconds for fromisoformat)
    latest_time = max(
        [parse_iso_datetime(session["created_at"]) for session in active_sessions]
    )
    return latest_time




def get_latest_automatic_upload_time(sftp, agency_sftp_username):
    """
    Get the latest modified timestamp from the SFTP server for a given agency.
    """
    remote_agency_dir = f"{REMOTE_DIR}/{agency_sftp_username}/uploads"
    print(remote_agency_dir)
    try:
        file_list = sftp.listdir_attr(remote_agency_dir)
        print(file_list)
        if not file_list:
            return None

        # Extract the latest modification time
        latest_time = max(
            [datetime.utcfromtimestamp(file_attr.st_mtime)
             for file_attr in file_list]
        )
        return latest_time
    except FileNotFoundError:
        print(
            f"⚠️ No 'uploads' directory found for agency: {agency_sftp_username}")
        return None


def download_agency_files(sftp, agencies, db):
    """
    Traverse SFTP server, check for valid agencies in agency_map, and download XML files.
    """
    try:
        # Ensure local download directory exists
        os.makedirs(LOCAL_DIR, exist_ok=True)

        agency_sftp_map = {}
        agency_id_map = {}

        for agency in agencies:
            agency_id = agency["id"]
            agency_name = agency["name"]

            sftp_user = db.get_sftp_user_by_agency_id(agency_id)

            if not sftp_user or not sftp_user["name"]:
                logging.warning(
                    f"❌ No SFTP user found for agency ID {agency_id}. Skipping.")
                continue

            agency_sftp_username = sftp_user["name"]
            agency_sftp_map[agency_name] = agency_sftp_username
            agency_id_map[agency_name] = agency_id

        # List all agency folders under /srv/sftp/
        try:
            agency_folders = sftp.listdir(REMOTE_DIR)
            logging.info(f"Agency folders are: {agency_folders}")
        except FileNotFoundError:
            logging.error(f"Remote directory '{REMOTE_DIR}' does not exist.")
            return

        for agency_name, agency_sftp_username in agency_sftp_map.items():

            logging.info(
                f"📁 Processing SFTP folder for agency: {agency_sftp_username}")
            remote_agency_uploads = f"{REMOTE_DIR}/{agency_sftp_username}/uploads"
            local_agency_dir = os.path.join(
                LOCAL_DIR, agency_name, "automatic_uploads")
            os.makedirs(local_agency_dir, exist_ok=True)

            try:
                file_list = sftp.listdir_attr(remote_agency_uploads)
            except FileNotFoundError:
                logging.warning(
                    f"Uploads folder not found for {agency_sftp_username}. Skipping.")
                continue
            except Exception as e:
                logging.error(
                    f"Error accessing uploads folder for {agency_sftp_username}: {e}")
                continue

            for file_attr in file_list:
                orig_name = file_attr.filename
                remote_file_path = f"{remote_agency_uploads}/{file_attr.filename}"
    
                unique_suffix = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
                filename_parts = os.path.splitext(file_attr.filename)
                unique_filename = f"{filename_parts[0]}_{unique_suffix}{filename_parts[1]}"
                local_file_path = os.path.join(
                    local_agency_dir, unique_filename)

                if file_attr.filename.endswith('.xml'):
                    try:
                        logging.info(
                            f"Downloading {remote_file_path} to {local_file_path}")
                        sftp.get(remote_file_path, local_file_path)
                        db.record_automatic_upload(
                            agency_id=agency_id_map[agency_name],
                            file_name=unique_filename,
                            orig_file_name=orig_name,
                            bucket_path=local_file_path,
                            upload_time=datetime.utcnow()
                        )
                    except Exception as e:
                        logging.error(
                            f"Error downloading {remote_file_path}: {e}")
                else:
                    logging.info(f"Ignoring non-XML file: {remote_file_path}")
        return True
    except Exception as e:
        logging.error(f"Error traversing SFTP directories: {e}")
        return False


def delete_processed_files(sftp, agency_map, remote_base_dir, local_base_dir, db):
    """
    Deletes processed XML files from both:
    - The SFTP server (agency uploads folder).
    - The local `sftp_download` directory.

    Args:
        sftp (paramiko.SFTPClient): SFTP client connection.
        agency_map (dict): Mapping of agencies from `agency_map.json`.
        remote_base_dir (str): Base directory on the SFTP server where agencies' folders are located.
        local_base_dir (str): Local base directory where downloaded XML files are stored.
    """
    try:
        # 1️⃣ Delete files from the SFTP server
        for agency_username in agency_map:
            agency = agency_map[agency_username]
            agency_id = agency["id"]

            sftp_user = db.get_sftp_user_by_agency_id(agency_id)
            if not sftp_user:
                continue
            sftp_username = sftp_user['name']
            remote_agency_uploads = f"{remote_base_dir}/{sftp_username}/uploads"

            try:
                file_list = sftp.listdir_attr(remote_agency_uploads)
            except FileNotFoundError:
                logging.warning(
                    f"Uploads folder not found for {agency_username}. Skipping remote deletion.")
                continue
            except Exception as e:
                logging.error(
                    f"Error accessing uploads folder for {agency_username}: {e}")
                continue

            for file_attr in file_list:
                remote_file_path = f"{remote_agency_uploads}/{file_attr.filename}"

                if file_attr.filename.endswith('.xml'):
                    try:
                        sftp.remove(remote_file_path)
                        logging.info(
                            f"Deleted remote processed file: {remote_file_path}")
                    except Exception as e:
                        logging.error(
                            f"Error deleting {remote_file_path} from SFTP: {e}")
                else:
                    logging.info(f"Skipping non-XML file: {remote_file_path}")

        logging.info("✅ Completed deleting all processed XML files from SFTP.")

        # 2️⃣ Delete files from the local `sftp_download` folder
        for agency_username in agency_map:
            local_agency_folder = os.path.join(local_base_dir, agency_username)

            if not os.path.exists(local_agency_folder):
                logging.warning(
                    f"Local folder '{local_agency_folder}' not found. Skipping local deletion.")
                continue

            # Walk through all subdirectories and files
            for root, dirs, files in os.walk(local_agency_folder):
                for file_name in files:
                    local_file_path = os.path.join(root, file_name)

                    # Only delete XML files
                    if file_name.endswith('.xml'):
                        try:
                            os.remove(local_file_path)
                            logging.info(
                                f"🗑️ Deleted local processed file: {local_file_path}")
                        except Exception as e:
                            logging.error(
                                f"❌ Error deleting {local_file_path} locally: {e}")
                    else:
                        logging.info(
                            f"🔄 Skipping non-XML file: {local_file_path}")

        logging.info(
            "✅ Completed deleting all processed XML files from local storage.")
        print("Successfully deleted all processed XML files from SFTP server and local storage.")

    except Exception as e:
        logging.error(f"❌ Error during deletion of processed XML files: {e}")
        print(f"Error: {e}")
