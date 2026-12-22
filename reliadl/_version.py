"""
The one place the ReliaDL version is written.

``pyproject.toml`` reads this literal at build time without importing the
package, and runtime modules import it, so a source checkout, an installed wheel
and the PyInstaller binary all report the same value without needing
distribution metadata. Keep it a plain string assignment.
"""

__version__ = "0.4.0"
