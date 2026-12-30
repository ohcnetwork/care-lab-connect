// Command labconnect-tray shows whether Lab Connect is running on a lab PC.
package main

import (
	"bytes"
	_ "embed"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"image"
	"image/color"
	"image/draw"
	"image/png"
	"net/http"
	"strings"
	"time"

	"fyne.io/systray"
)

type health struct {
	WorkerRunning bool `json:"worker_running"`
	CareReachable bool `json:"care_reachable"`
	HeldSamples   int  `json:"held_samples"`
	SilentDevices []struct {
		Name    string `json:"name"`
		Minutes int    `json:"minutes"`
	} `json:"silent_devices"`
	ClosedPrograms []string `json:"closed_programs"`
}

// CARE logo mark from ohcnetwork/care_fe public/images/care_logo_mark.svg (MIT), cropped and rendered at each size.
var (
	//go:embed care-16.png
	logo16 []byte
	//go:embed care-32.png
	logo32 []byte
)

var (
	green = color.RGBA{0x1e, 0x8e, 0x3e, 0xff}
	amber = color.RGBA{0xf2, 0x99, 0x00, 0xff}
	red   = color.RGBA{0xd9, 0x30, 0x25, 0xff}
)

func main() {
	console := flag.String("console", "https://localhost", "console URL")
	flag.Parse()
	url := strings.TrimRight(*console, "/")
	systray.Run(func() {
		systray.SetTitle("CARE Lab Connect")
		open := systray.AddMenuItem("Open console", "")
		quit := systray.AddMenuItem("Quit", "")
		go func() {
			for {
				select {
				case <-open.ClickedCh:
					openURL(url)
				case <-quit.ClickedCh:
					systray.Quit()
				}
			}
		}()
		go func() {
			for {
				h, err := fetch(url)
				shade, reason := status(serviceRunning(), h, err)
				systray.SetIcon(icon(shade))
				systray.SetTooltip("Lab Connect: " + reason)
				time.Sleep(30 * time.Second)
			}
		}()
	}, nil)
}

func fetch(url string) (*health, error) {
	client := http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(url + "/health/status/")
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	var h health
	return &h, json.NewDecoder(resp.Body).Decode(&h)
}

func status(service error, h *health, err error) (color.RGBA, string) {
	switch {
	case service != nil:
		return red, service.Error()
	case err != nil:
		return red, "console is not answering"
	}
	held := ""
	if h.HeldSamples == 1 {
		held = " · 1 sample held in Clinical review"
	} else if h.HeldSamples > 1 {
		held = fmt.Sprintf(" · %d samples held in Clinical review", h.HeldSamples)
	}
	switch {
	case !h.WorkerRunning:
		return amber, "worker is not running" + held
	case !h.CareReachable:
		return amber, "CARE could not be reached" + held
	case len(h.ClosedPrograms) > 0:
		return amber, fmt.Sprintf("the analyzer company's program for %s%s is not open", h.ClosedPrograms[0], more(len(h.ClosedPrograms))) + held
	case len(h.SilentDevices) > 0:
		s := h.SilentDevices[0]
		return amber, fmt.Sprintf("no results from %s for %d min%s — open the console to see what to check", s.Name, s.Minutes, more(len(h.SilentDevices))) + held
	}
	return green, "running" + held
}

func more(total int) string {
	if total < 2 {
		return ""
	}
	return fmt.Sprintf(" (and %d more)", total-1)
}

// icon draws a status dot on the CARE logo at 16 and 32 px and packs both PNGs into an ICO, which Windows accepts.
func icon(shade color.RGBA) []byte {
	var images [][]byte
	for _, src := range [][]byte{logo16, logo32} {
		logo, _ := png.Decode(bytes.NewReader(src))
		size := logo.Bounds().Dx()
		img := image.NewRGBA(logo.Bounds())
		draw.Draw(img, img.Bounds(), logo, image.Point{}, draw.Src)
		// A white ring keeps the dot readable on dark and light taskbars.
		r, c := size*9/32, size-size*9/32
		for y := range size {
			for x := range size {
				switch d := (2*x-2*c+1)*(2*x-2*c+1) + (2*y-2*c+1)*(2*y-2*c+1); {
				case d <= 4*(r-size/16)*(r-size/16):
					img.Set(x, y, shade)
				case d <= 4*r*r:
					img.Set(x, y, color.White)
				}
			}
		}
		var p bytes.Buffer
		png.Encode(&p, img)
		images = append(images, p.Bytes())
	}
	ico := []byte{0, 0, 1, 0, byte(len(images)), 0}
	offset := 6 + 16*len(images)
	for i, p := range images {
		size := byte(16 << i)
		ico = append(ico, size, size, 0, 0, 1, 0, 32, 0)
		ico = binary.LittleEndian.AppendUint32(ico, uint32(len(p)))
		ico = binary.LittleEndian.AppendUint32(ico, uint32(offset))
		offset += len(p)
	}
	for _, p := range images {
		ico = append(ico, p...)
	}
	return ico
}
