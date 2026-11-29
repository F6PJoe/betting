"""Run this once after installing Python to install all required packages."""
import subprocess, sys

packages = [
    "gspread", "google-auth", "requests", "scipy",
    "pandas", "nfl_data_py", "appdirs", "fastparquet",  # NFL model (nflverse data)
    # pdfplumber dropped 2026-11-28 with the WR-CB matchup sheet — it was the
    # only PDF this model read.
]
for pkg in packages:
    print(f"Installing {pkg} ...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])

print("\nAll packages installed successfully!")
