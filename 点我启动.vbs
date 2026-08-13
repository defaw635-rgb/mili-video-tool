Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = base & "\runtime\python\pythonw.exe"
python = base & "\runtime\python\python.exe"
app = base & "\batch_video_mixer.py"
If fso.FileExists(pythonw) Then
    shell.Run Chr(34) & pythonw & Chr(34) & " " & Chr(34) & app & Chr(34), 1, False
Else
    shell.Run Chr(34) & python & Chr(34) & " " & Chr(34) & app & Chr(34), 1, False
End If
