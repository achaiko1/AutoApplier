' Runs a PowerShell script with no window at all. Scheduled tasks that start powershell.exe directly
' flash a console (or Windows Terminal) for a moment even with -WindowStyle Hidden; wscript never shows one.
' Usage: wscript.exe run-hidden.vbs <script.ps1> [args...]
Set sh = CreateObject("WScript.Shell")
args = ""
For i = 1 To WScript.Arguments.Count - 1
  args = args & " """ & WScript.Arguments(i) & """"
Next
WScript.Quit sh.Run("powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ _
  & WScript.Arguments(0) & """" & args, 0, True)
