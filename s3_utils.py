import os
import glob
import boto3
import shutil
import zipfile, tempfile
from datetime import datetime
from dotenv import load_dotenv
from logger_utils import get_logger
logging, log_file_path = get_logger("pipeline")
load_dotenv()

def zip_and_upload_to_s3(complete_path=None):
    """
    Zips provided XML files and uploads them to an S3 bucket.
    
    Args:
        complete_path (str): Path to the complete.xml file (optional).
    """
    # Initialize S3 resource
    s3 = boto3.resource(
        service_name=os.environ.get("SERVICE_NAME"),
        region_name=os.environ.get("REGION_NAME"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_KEY")
    )
    
    s3_bucket_name = os.environ.get("BUCKET_NAME")
    # Generate zip filename based on current date and time
    date_str = datetime.now().strftime('%Y%m%d')
    time_str = datetime.now().strftime('%H%M')
    zip_filename = f"{date_str}{time_str}.zip"
    
    # Create a zip file and add provided XML files
    with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zipf:
        if complete_path and os.path.exists(complete_path):
            zipf.write(complete_path, arcname="complete.xml")
    
    # Define the S3 folder and key
    s3_folder = f"ai_agent/listings-full/{date_str}/"
    s3_key = f"{s3_folder}{zip_filename}"
    
    # Upload the zip file to S3
    s3.Bucket(s3_bucket_name).upload_file(Filename=zip_filename, Key=s3_key)
    logging.info(f"Uploaded {zip_filename} to S3 bucket under {s3_key}")
    
    # Remove the local zip file after upload
    os.remove(zip_filename)
    logging.info(f"Deleted local file {zip_filename}")

def upload_complete_xml_to_internal_s3(complete_path="complete.xml"):
    """
    Uploads the system-level complete.xml to internal S3 under:
    active_listings/complete/YYYYMMDD_HHMM.zip
    """

    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    new_filename = f"complete_{timestamp}.xml"

    # Copy and rename the XML file to a temp directory
    temp_dir = tempfile.gettempdir()
    renamed_xml_path = os.path.join(temp_dir, new_filename)
    shutil.copy(complete_path, renamed_xml_path)

    # Create zip
    zip_filename = f"{timestamp}.zip"
    zip_path = os.path.join(temp_dir, zip_filename)

    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
        zipf.write(renamed_xml_path, arcname=new_filename)

    s3 = boto3.resource(
        service_name=os.environ.get("SERVICE_NAME_INTERNAL"),
        region_name=os.environ.get("REGION_NAME_INTERNAL"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_INTERNAL"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_KEY_INTERNAL")
    )
    s3_bucket_name = os.environ.get("BUCKET_NAME_INTERNAL")
    s3_key = f"active_listings/{zip_filename}"

    s3.Bucket(s3_bucket_name).upload_file(Filename=zip_path, Key=s3_key)

    logging.info(f"✅ Uploaded system-level complete.xml to internal S3: {s3_key}")
    os.remove(zip_path)
    os.remove(renamed_xml_path)

def upload_agency_converted_files_to_internal_s3(processed_dir):
    """
    Zips each agency's *_converted.xml file as complete.xml and uploads to:
    users/<agency>/active_listings/<YYYYMMDD_HHMM>.zip
    """
    import tempfile
    import zipfile

    s3 = boto3.resource(
        service_name=os.environ.get("SERVICE_NAME_INTERNAL"),
        region_name=os.environ.get("REGION_NAME_INTERNAL"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_INTERNAL"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_KEY_INTERNAL")
    )
    s3_bucket_name = os.environ.get("BUCKET_NAME_INTERNAL")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")

    converted_files = glob.glob(os.path.join(processed_dir, "*_converted.xml"))

    for path in converted_files:
        agency = os.path.basename(path).split("_converted.xml")[0]
        zip_name = f"{timestamp}.zip"
        zip_path = os.path.join(tempfile.gettempdir(), zip_name)

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            # Store as complete.xml inside the zip (even if original file was agency_converted.xml)
            zipf.write(path, arcname=f"{agency}_{timestamp}_complete.xml")

        s3_key = f"users/{agency}/active_listings/{zip_name}"
        s3.Bucket(s3_bucket_name).upload_file(Filename=zip_path, Key=s3_key)

        logging.info(f"✅ Uploaded converted.xml for {agency} as {agency}_{timestamp}_complete.xml to internal S3: {s3_key}")
        os.remove(zip_path)


def upload_downloaded_xml_to_s3(source_dir="sftp_download"):
    """
    For each agency folder in `sftp_download/`, zip its contents and upload to:
    users/<agency-name>/automatic_agency_uploads/<timestamp>.zip
    """
    import os
    import zipfile
    import tempfile
    from datetime import datetime
    import boto3

    timestamp = datetime.now().strftime("%Y%m%d")
    s3 = boto3.resource(
        service_name=os.environ.get("SERVICE_NAME_INTERNAL"),
        region_name=os.environ.get("REGION_NAME_INTERNAL"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_INTERNAL"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_KEY_INTERNAL")
    )
    s3_bucket_name = os.environ.get("BUCKET_NAME_INTERNAL")

    for agency_name in os.listdir(source_dir):
        agency_path = os.path.join(source_dir, agency_name)
        if os.path.isdir(agency_path):
            zip_name = f"{timestamp}.zip"
            zip_path = os.path.join(tempfile.gettempdir(), zip_name)

            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for root, _, files in os.walk(agency_path):
                    for file in files:
                        full_path = os.path.join(root, file)
                        arcname = os.path.relpath(full_path, agency_path)  # relative to agency folder
                        zipf.write(full_path, arcname)

            s3_key = f"users/{agency_name}/agency_uploads/{zip_name}"
            s3.Bucket(s3_bucket_name).upload_file(Filename=zip_path, Key=s3_key)

            logging.info(f"Uploaded agency folder '{agency_name}' to S3: {s3_key}")
            os.remove(zip_path)

    
def upload_pipeline_logs_to_s3(log_file_path):
    """
    Uploads the plain .txt log file to S3 under:
    logs/pipelineLog_<timestamp>.log
    """
    import os
    from datetime import datetime
    import boto3

    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    log_filename = f"pipelineLog_{timestamp}.log"

    s3 = boto3.resource(
        service_name=os.environ.get("SERVICE_NAME_INTERNAL"),
        region_name=os.environ.get("REGION_NAME_INTERNAL"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_INTERNAL"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_KEY_INTERNAL")
    )
    s3_bucket_name = os.environ.get("BUCKET_NAME_INTERNAL")
    s3_key = f"logs/{log_filename}"

    s3.Bucket(s3_bucket_name).upload_file(Filename=log_file_path, Key=s3_key)

    logging.info(f"Uploaded pipeline log to S3: {s3_key}")