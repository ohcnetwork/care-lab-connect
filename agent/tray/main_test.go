package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"image/color"
	"image/png"
	"testing"
)

func TestStatus(t *testing.T) {
	parse := func(s string) *health {
		var h health
		if err := json.Unmarshal([]byte(s), &h); err != nil {
			t.Fatal(err)
		}
		return &h
	}
	ok := `"worker_running": true, "care_reachable": true`
	cases := []struct {
		service error
		h       *health
		err     error
		shade   any
		reason  string
	}{
		{nil, parse(`{` + ok + `}`), nil, green, "running"},
		{nil, parse(`{` + ok + `, "held_samples": 23}`), nil, green, "running · 23 samples held in Clinical review"},
		{nil, parse(`{` + ok + `, "held_samples": 1}`), nil, green, "running · 1 sample held in Clinical review"},
		{errors.New("gateway service is stopped"), nil, nil, red, "gateway service is stopped"},
		{nil, nil, errors.New("refused"), red, "console is not answering"},
		{nil, parse(`{"care_reachable": true}`), nil, amber, "worker is not running"},
		{nil, parse(`{"worker_running": true, "held_samples": 2}`), nil, amber, "CARE could not be reached · 2 samples held in Clinical review"},
		{nil, parse(`{` + ok + `, "silent_devices": [{"name": "ADX Heme 340", "minutes": 42}]}`), nil, amber,
			"no results from ADX Heme 340 for 42 min — open the console to see what to check"},
		{nil, parse(`{` + ok + `, "silent_devices": [{"name": "A", "minutes": 31}, {"name": "B", "minutes": 35}]}`), nil, amber,
			"no results from A for 31 min (and 1 more) — open the console to see what to check"},
		{nil, parse(`{` + ok + `, "closed_programs": ["AutoChem"], "silent_devices": [{"name": "AutoChem", "minutes": 42}]}`), nil, amber,
			"the analyzer company's program for AutoChem is not open"},
	}
	for _, c := range cases {
		shade, reason := status(c.service, c.h, c.err)
		if shade != c.shade || reason != c.reason {
			t.Errorf("got %v %q, want %v %q", shade, reason, c.shade, c.reason)
		}
	}
}

func TestIconIsLogoWithDotInsideICO(t *testing.T) {
	ico := icon(amber)
	if !bytes.Equal(ico[:6], []byte{0, 0, 1, 0, 2, 0}) {
		t.Fatal("not a two-image ICO header")
	}
	for i, size := range []int{16, 32} {
		entry := ico[6+16*i:]
		if int(entry[0]) != size {
			t.Fatalf("entry %d is %d px", i, entry[0])
		}
		offset := binary.LittleEndian.Uint32(entry[12:])
		img, err := png.Decode(bytes.NewReader(ico[offset:]))
		if err != nil || img.Bounds().Dx() != size {
			t.Fatalf("bad %d px image: %v", size, err)
		}
		at := func(x, y int) color.RGBA { return color.RGBAModel.Convert(img.At(x, y)).(color.RGBA) }
		dot := size - size*9/32
		if at(dot, dot) != amber {
			t.Errorf("%d px: no status dot", size)
		}
		// The logo's centre is a dark green cross, untouched by the dot.
		if c := at(size/2, size/2); c.A != 0xff || c.G <= c.R || c == amber {
			t.Errorf("%d px: logo missing, got %v", size, c)
		}
	}
}
