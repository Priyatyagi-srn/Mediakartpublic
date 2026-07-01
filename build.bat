@echo off
echo ============================================
echo  Mediakart Agent - Build .exe
echo ============================================
echo.
echo Installing PyInstaller...
pip install pyinstaller

echo.
echo Building agent.exe...
pyinstaller --onefile --noconsole --name "MediakartAgent" agent.py

echo.
echo Building installer.exe...
pyinstaller --onefile --name "MediakartInstaller" installer.py

echo.
echo ============================================
echo  Done!
echo  dist\MediakartInstaller.exe  - Run on employee PCs
echo  dist\MediakartAgent.exe      - The agent itself
echo ============================================
pause
