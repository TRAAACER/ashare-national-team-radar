Option Explicit
Dim Shell, FSO, BaseDir, Pyw, App, Quote
Set Shell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
BaseDir = FSO.GetParentFolderName(WScript.ScriptFullName)
Pyw = ".\.venv\Scripts\pythonw.exe"
App = ".\app.py"
Quote = Chr(34)
Shell.CurrentDirectory = BaseDir
If Not FSO.FileExists(Pyw) Or Not FSO.FileExists(App) Then
  MsgBox "Missing .venv or app.py. See README.md.", vbExclamation, "GJDJK"
  WScript.Quit 1
End If
On Error Resume Next
Shell.Run Quote & Pyw & Quote & " " & Quote & App & Quote, 0, False
If Err.Number <> 0 Then
  MsgBox "Could not launch GJDJK: " & Err.Description, vbExclamation, "GJDJK"
  WScript.Quit 1
End If
