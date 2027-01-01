"""Start KiSpice from the folder "app" beside this file, for KiSpice-Setup.exe: python kispice_setup.py install | uninstall --yes"""

import os
import sys

os.environ["KISPICE_SETUP"] = "1"  # the installer removes the program itself
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))

from kispice.__main__ import main  # noqa: E402

sys.exit(main())
