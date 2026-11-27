Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonwPath = baseDir & "\venv\Scripts\pythonw.exe"
mainScript = baseDir & "\main.py"

shell.CurrentDirectory = baseDir
shell.Run """" & pythonwPath & """ """ & mainScript & """", 0, False
