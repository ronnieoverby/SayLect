' Double-click to start SayLect with no console window.
' SayLect runs in the system tray; look for the blue speaker icon.
' Paths are resolved relative to this .vbs file, so the repo is portable.
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = scriptDir & "\.venv\Scripts\pythonw.exe"
saylect = scriptDir & "\saylect.py"
Set sh = CreateObject("WScript.Shell")
sh.Run """" & pythonw & """ """ & saylect & """", 0, False
