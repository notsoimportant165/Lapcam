Set WshShell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
BaseDir = FSO.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = BaseDir
PythonW = BaseDir & "\.venv\Scripts\pythonw.exe"
MainPy = BaseDir & "\main.py"
WshShell.Run """" & PythonW & """ """ & MainPy & """", 0, False
