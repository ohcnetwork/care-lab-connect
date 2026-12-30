package main

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

// programState reports whether the program at path is running, or "" if Windows can't say.
// shortcut: matches the file name only, because LocalService may not read the full path of a
// signed-in user's process. Compare full paths if two programs ever share a name.
func programState(path string) string {
	snapshot, e := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	if e != nil {
		return ""
	}
	defer windows.CloseHandle(snapshot)
	var p windows.ProcessEntry32
	p.Size = uint32(unsafe.Sizeof(p))
	for e = windows.Process32First(snapshot, &p); e == nil; e = windows.Process32Next(snapshot, &p) {
		if strings.EqualFold(windows.UTF16ToString(p.ExeFile[:]), filepath.Base(path)) {
			return "running"
		}
	}
	if !errors.Is(e, windows.ERROR_NO_MORE_FILES) {
		return ""
	}
	if _, e = os.Stat(path); errors.Is(e, fs.ErrNotExist) {
		return "missing"
	}
	return "closed"
}
