import sys
import os

# Add final_pipeline directory to sys.path so bare imports resolve
_fp_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _fp_dir not in sys.path:
    sys.path.insert(0, _fp_dir)
