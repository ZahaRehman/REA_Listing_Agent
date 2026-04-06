# final_pipeline package
import sys
import os

# Ensure the final_pipeline directory itself is on sys.path so that
# bare imports like `from constants import ...` resolve correctly
# whether the package is run as a module or the folder is the working directory.
_pkg_dir = os.path.dirname(os.path.abspath(__file__))
if _pkg_dir not in sys.path:
    sys.path.insert(0, _pkg_dir)
