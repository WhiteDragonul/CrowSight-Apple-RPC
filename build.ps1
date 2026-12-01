# Builds a single windowless exe: dist\AppleMusicRPC.exe
# Requires: pip install pyinstaller (plus requirements.txt)
pyinstaller --onefile --noconsole --name AppleMusicRPC main.py
