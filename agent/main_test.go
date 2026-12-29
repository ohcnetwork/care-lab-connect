package main

import (
	"bytes"
	"regexp"
	"testing"
)

func TestLogLinesCarryLocalOffset(t *testing.T) {
	var b bytes.Buffer
	if n, e := (localClock{&b}).Write([]byte("hello\n")); n != 6 || e != nil {
		t.Fatal(n, e)
	}
	if !regexp.MustCompile(`^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d [+-]\d{4} hello\n$`).Match(b.Bytes()) {
		t.Fatalf("%q", b.String())
	}
}
