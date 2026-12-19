Option Explicit
Dim fso, sh, base, exe
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
base = fso.GetParentFolderName(WScript.ScriptFullName)
exe = base & "\LePaoStudio.exe"
If fso.FileExists(exe) Then
    sh.Run """" & exe & """", 1, False
ElseIf fso.FileExists(base & "\app.py") Then
    sh.Run "pythonw.exe """ & base & "\app.py""", 0, False
Else
    MsgBox "LePaoStudio.exe was not found.", vbExclamation, "LePao Studio"
End If
