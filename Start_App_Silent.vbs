Option Explicit

Dim shell, fso, appDir, launcher
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
launcher = fso.BuildPath(appDir, "Start_App.bat")

If Not fso.FileExists(launcher) Then
    MsgBox "Khong tim thay launcher: " & launcher, vbCritical, "Auto Compare Video"
    WScript.Quit 1
End If

shell.Run "cmd.exe /d /c """ & launcher & """", 0, False
