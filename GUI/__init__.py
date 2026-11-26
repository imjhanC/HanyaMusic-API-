"""
HanyaMusic Cluster Management GUI Package.
"""

from GUI.dashboard import HAS_GUI, ClusterManagerGUI
from GUI.theme import *
from GUI import dashboard_func

def is_gui_available() -> bool:
    """Return True if CustomTkinter and Tkinter are available."""
    return HAS_GUI

__all__ = ["ClusterManagerGUI", "is_gui_available", "HAS_GUI", "dashboard_func"]
