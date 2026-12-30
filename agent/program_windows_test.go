package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestProgramState(t *testing.T) {
	self, e := os.Executable()
	if e != nil {
		t.Fatal(e)
	}
	idle := filepath.Join(t.TempDir(), "labconnect-idle.exe")
	if e := os.WriteFile(idle, nil, 0600); e != nil {
		t.Fatal(e)
	}
	for path, want := range map[string]string{
		strings.ToUpper(self): "running",
		idle:                  "closed",
		idle + ".gone.exe":    "missing",
	} {
		if got := programState(path); got != want {
			t.Errorf("%s: got %q, want %q", path, got, want)
		}
	}
}
