' Double-click to start SayLect with no console window.
' It runs quietly in the system tray (look for the blue speaker icon).
Set sh = CreateObject("WScript.Shell")
sh.Run """C:\Users\neroh\Downloads\tts\.venv\Scripts\pythonw.exe"" ""C:\Users\neroh\Downloads\tts\saylect.py""", 0, False
