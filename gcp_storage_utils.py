import os
from dotenv import load_dotenv
from google.cloud import storage
from logger_utils import get_logger

logging, log_file_path = get_logger("pipeline")
load_dotenv()


def _get_gcp_storage_client():
    """
    Helper function to create and return a GCP Storage client.
    Uses GCP_STORAGE_CREDENTIALS_PATH environment variable or Application Default Credentials.
    
    Returns:
        google.cloud.storage.Client: GCP Storage client instance
    """
    credentials_path = os.environ.get("GCP_STORAGE_CREDENTIALS_PATH")
    
    if credentials_path:
        if not os.path.exists(credentials_path):
            raise FileNotFoundError(f"GCP credentials file not found: {credentials_path}")
        client = storage.Client.from_service_account_json(credentials_path)
        logging.info(f"Initialized GCP Storage client using credentials: {credentials_path}")
    else:
        # Fallback to Application Default Credentials
        client = storage.Client()
        logging.info("Initialized GCP Storage client using Application Default Credentials")
    
    return client


def upload_file_to_gcp(bucket_name, source_file_path, destination_blob_name):
    """
    Upload a file to GCP Storage bucket.
    
    Args:
        bucket_name (str): Name of the GCP Storage bucket
        source_file_path (str): Local file path to upload
        destination_blob_name (str): Destination blob name (path) in the bucket
        
    Returns:
        str: The blob name if successful
        
    Raises:
        FileNotFoundError: If source file doesn't exist
        Exception: If upload fails
    """
    if not os.path.exists(source_file_path):
        raise FileNotFoundError(f"Source file not found: {source_file_path}")
    
    try:
        client = _get_gcp_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(destination_blob_name)
        blob.upload_from_filename(source_file_path)
        logging.info(f"Uploaded {source_file_path} to gs://{bucket_name}/{destination_blob_name}")
        return destination_blob_name
    except Exception as e:
        logging.error(f"Failed to upload {source_file_path} to GCP Storage: {e}")
        raise


def download_file_from_gcp(bucket_name, source_blob_name, destination_file_path):
    """
    Download a file from GCP Storage bucket.
    
    Args:
        bucket_name (str): Name of the GCP Storage bucket
        source_blob_name (str): Source blob name (path) in the bucket
        destination_file_path (str): Local file path to save the downloaded file
        
    Returns:
        str: The destination file path if successful
        
    Raises:
        Exception: If download fails or blob doesn't exist
    """
    try:
        client = _get_gcp_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(source_blob_name)
        
        # Create directory if it doesn't exist
        dest_dir = os.path.dirname(destination_file_path)
        if dest_dir:
            os.makedirs(dest_dir, exist_ok=True)
        
        blob.download_to_filename(destination_file_path)
        logging.info(f"Downloaded gs://{bucket_name}/{source_blob_name} to {destination_file_path}")
        return destination_file_path
    except Exception as e:
        logging.error(f"Failed to download {source_blob_name} from GCP Storage: {e}")
        raise


def list_blobs_in_gcp(bucket_name, prefix=None):
    """
    List blobs in a GCP Storage bucket.
    
    Args:
        bucket_name (str): Name of the GCP Storage bucket
        prefix (str, optional): Prefix to filter blobs (e.g., 'folder/subfolder/')
        
    Returns:
        list: List of blob names (strings)
    """
    try:
        client = _get_gcp_storage_client()
        bucket = client.bucket(bucket_name)
        if prefix:
            blobs = bucket.list_blobs(prefix=prefix)
        else:
            blobs = bucket.list_blobs()
        
        blob_names = [blob.name for blob in blobs]
        logging.info(f"Listed {len(blob_names)} blobs from bucket {bucket_name}" + 
                    (f" with prefix '{prefix}'" if prefix else ""))
        return blob_names
    except Exception as e:
        logging.error(f"Failed to list blobs from bucket {bucket_name}: {e}")
        raise


def delete_blob_from_gcp(bucket_name, blob_name):
    """
    Delete a blob from GCP Storage bucket.
    
    Args:
        bucket_name (str): Name of the GCP Storage bucket
        blob_name (str): Name of the blob to delete
        
    Returns:
        bool: True if successful
        
    Raises:
        Exception: If deletion fails
    """
    try:
        client = _get_gcp_storage_client()
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        blob.delete()
        logging.info(f"Deleted blob gs://{bucket_name}/{blob_name}")
        return True
    except Exception as e:
        logging.error(f"Failed to delete blob {blob_name} from bucket {bucket_name}: {e}")
        raise
