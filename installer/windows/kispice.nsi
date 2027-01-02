; KiSpice-Setup.exe: installs, updates or repairs the button of KiSpice in KiCad, for this user, without administrator rights.
; Settings > Apps lists KiSpice and removes it. The work is in kispice/install.py and kispice/remove.py. installer/windows/build.py makes this file.
; /S runs without windows. Exit code: 0 done, 2 error, 3 a newer version is installed, 4 KiCad is open, 5 no KiCad.
Unicode true
ManifestDPIAware true
SetCompressor /SOLID lzma

!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\KiSpice"
!define WEBSITE "https://github.com/Hydr0neFN/KiSpice"

Name "KiSpice ${VERSION}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\KiSpice"     ; fixed: kispice/remove.py looks for Uninstall.exe here
RequestExecutionLevel user
BrandingText "KiSpice ${VERSION}"
ShowInstDetails show
ShowUninstDetails show
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "KiSpice"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "KiSpice Setup"
VIAddVersionKey "CompanyName" "Hydr0neFN"
VIAddVersionKey "LegalCopyright" "Apache-2.0"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

Var Old
Var WelcomeText

!define MUI_ICON "kispice.ico"
!define MUI_UNICON "kispice.ico"
!define MUI_WELCOMEFINISHPAGE_BITMAP "welcome.bmp"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "KiSpice ${VERSION}"
!define MUI_WELCOMEPAGE_TEXT "$WelcomeText"
!define MUI_FINISHPAGE_TITLE "KiSpice is ready"
!define MUI_FINISHPAGE_TEXT "1. Start KiCad and open a schematic.$\r$\n$\r$\n2. Click the button of KiSpice in the toolbar. The first start needs the internet and about a minute.$\r$\n$\r$\nTo remove KiSpice: Windows Settings › Apps."
!define MUI_FINISHPAGE_LINK "Examples and help"
!define MUI_FINISHPAGE_LINK_LOCATION "${WEBSITE}#first-steps"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function .onInit
  ReadRegStr $Old HKCU "${UNINST_KEY}" "DisplayVersion"
  StrCpy $WelcomeText "Setup puts the button of KiSpice in KiCad. If KiSpice is there already, Setup updates or repairs it.$\r$\n$\r$\n"
  ${If} $Old == "${VERSION}"
    StrCpy $WelcomeText "KiSpice ${VERSION} is installed already. Setup tests it and installs it again.$\r$\n$\r$\n"
  ${ElseIf} $Old != ""
    StrCpy $WelcomeText "KiSpice $Old is installed. Setup replaces it with ${VERSION}.$\r$\n$\r$\n"
  ${EndIf}
  StrCpy $WelcomeText "$WelcomeTextYour projects, your bench files and the other plugins of KiCad stay as they are. Setup switches on the KiCad API, because KiSpice needs it.$\r$\n$\r$\nClose KiCad, then click Install."
FunctionEnd

Section
  ; Run from a temporary folder first: when it cannot install, nothing stays on this PC.
  InitPluginsDir
  SetOutPath "$PLUGINSDIR\new"
  File /r "${STAGE}\*.*"
  SetOutPath "$PLUGINSDIR"
  StrCpy $1 ""
  again:
  nsExec::ExecToLog '"$PLUGINSDIR\new\python\python.exe" "$PLUGINSDIR\new\kispice_setup.py" install$1'
  Pop $0
  ${If} $0 == "4"
    MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "KiCad is open. Close KiCad and click Retry." /SD IDCANCEL IDRETRY again
  ${ElseIf} $0 == "3"
    MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "A newer version of KiSpice is installed. Replace it with ${VERSION}?" /SD IDNO IDNO stop
    StrCpy $1 " --force"
    Goto again
  ${ElseIf} $0 == "5"
    MessageBox MB_YESNO|MB_ICONEXCLAMATION "KiSpice needs KiCad 9.0.1 or later, and Setup did not find it. Install KiCad, start it once, then open this Setup again.$\r$\n$\r$\nOpen the download page of KiCad?" /SD IDNO IDNO stop
    ExecShell "open" "https://www.kicad.org/download/windows/"
  ${EndIf}
  stop:
  ${If} $0 != "0"
    ${If} $0 == "error"
    ${OrIf} $0 == "timeout"
      StrCpy $0 2
    ${EndIf}
    SetErrorLevel $0
    Abort "KiSpice was not installed. The text above says why."
  ${EndIf}

  ; The program for Settings > Apps: it removes KiSpice also when KiCad is gone.
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\app"
  SetOutPath "$INSTDIR"
  File /r "${STAGE}\*.*"
  File /oname=kispice.ico "kispice.ico"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "KiSpice"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "Hydr0neFN"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\kispice.ico"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "URLInfoAbout" "${WEBSITE}"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" "$0"
  SetErrorLevel 0
SectionEnd

Section "Uninstall"
  SetOutPath "$TEMP"
  again:
  nsExec::ExecToLog '"$INSTDIR\python\python.exe" "$INSTDIR\kispice_setup.py" uninstall --yes'
  Pop $0
  ${If} $0 == "2"       ; KiCad is open: nothing changed
    MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "KiCad is open. Close KiCad and click Retry." /SD IDCANCEL IDRETRY again
    SetErrorLevel 4
    Abort "KiSpice stays installed."
  ${ElseIf} $0 != "0"
    MessageBox MB_YESNO|MB_ICONEXCLAMATION "KiSpice could not remove everything. The details name what stays.$\r$\n$\r$\nRemove the program all the same?" /SD IDYES IDYES goon
    SetErrorLevel 2
    Abort "KiSpice stays installed."
  ${EndIf}
  goon:
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\app"
  Delete "$INSTDIR\kispice_setup.py"
  Delete "$INSTDIR\kispice.ico"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNINST_KEY}"
SectionEnd
