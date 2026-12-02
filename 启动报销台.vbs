Option Explicit
Dim shell, fs, root, exe
Set shell = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
root = fs.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
exe = fs.BuildPath(root, ".venv\Scripts\pythonw.exe")
If Not fs.FileExists(exe) Then exe = fs.BuildPath(root, ".venv\Scripts\python.exe")
shell.Run Chr(34) & exe & Chr(34) & " -m desktop.app", 0, False
