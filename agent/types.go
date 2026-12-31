package main

import (
	"errors"
	"time"
)

const maxWire = 1 << 20
const responseTimeout = 5 * time.Second

var errBoundary = errors.New("invalid protocol boundary")
var errIdentity = errors.New("connection identity mismatch")

type settings struct {
	Server         string `json:"server"`
	StateDir       string `json:"state_dir"`
	CredentialFile string `json:"credential_file"`
	CAFile         string `json:"ca_file"`
	PollMS         int    `json:"poll_ms"`
}

type connection struct {
	Transport   string `json:"transport"`
	Listen      string `json:"listen"`
	PeerIP      string `json:"peer_ip"`
	PushAddress string `json:"push_address"`
	Port        string `json:"port"`
	Baud        int    `json:"baud"`
	Program     string `json:"program"`
}

type device struct {
	ID           string     `json:"id"`
	Profile      string     `json:"profile"`
	Gateway      gateway    `json:"gateway"`
	Capabilities []string   `json:"capabilities"`
	Connection   connection `json:"connection"`
	Paused       bool       `json:"paused"`
	Status       string     `json:"status"`
}

func (d device) can(direction string) bool {
	for _, s := range d.Capabilities {
		if s == direction {
			return true
		}
	}
	return false
}
func (d device) active() bool {
	return !d.Paused && (d.Status == "simulated" || d.Status == "bench_verified")
}

func (d device) validate() error {
	g, ok := d.driver()
	if d.ID == "" || !ok {
		return errIdentity
	}
	return g.check(d)
}

type configuration struct {
	Version int      `json:"contract_version"`
	Devices []device `json:"devices"`
}

type transmission struct {
	ByteCount     int    `json:"byte_count"`
	ExpectedBytes int    `json:"expected_bytes"`
	ACKClass      string `json:"ack_class"`
}

type delivery struct {
	Transmission *transmission `json:"-"`
	Armed        bool          `json:"armed,omitempty"`
	DeviceID     string        `json:"device_id"`
	DeliveryID   string        `json:"delivery_id"`
	AttemptID    string        `json:"attempt_id"`
	Revision     int           `json:"revision"`
	Wire         []byte        `json:"wire_b64,omitempty"`
}
type receipt struct {
	DeviceID   string         `json:"device_id"`
	Profile    string         `json:"profile"`
	EdgeID     string         `json:"edge_id"`
	CapturedAt time.Time      `json:"captured_at"`
	Digest     string         `json:"digest"`
	Wire       []byte         `json:"wire_b64"`
	Metadata   map[string]any `json:"metadata"`
}
type outcome struct {
	Transmission *transmission `json:"transmission,omitempty"`
	DeviceID     string        `json:"device_id"`
	AttemptID    string        `json:"attempt_id"`
	Outcome      string        `json:"outcome"`
	Response     []byte        `json:"response_b64,omitempty"`
}
