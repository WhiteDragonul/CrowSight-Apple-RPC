# Builds a single windowless exe: dist\AppleMusicRPC.exe
# Requires: pip install pyinstaller (plus requirements.txt)
pyinstaller --onefile --noconsole --name AppleMusicRPC --icon assets\icon.ico --add-data "assets\icon.png;assets" main.py
