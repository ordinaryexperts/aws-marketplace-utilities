import os
import sys

# ami_scan.py is a script that imports its sibling as `ami_scan_lib`
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
