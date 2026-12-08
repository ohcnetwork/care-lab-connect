package main

import (
	"bytes"
	"context"
	"fmt"
	"net"
	"strings"
	"time"
)

// ADX HL7 v2.3.1 family over MLLP, per the vendor HL7 interface manuals. The gateway
// only frames, ACKs and relays; each model's codes live in its profile on the server.
// A new model that uses ORU^R01 and ORM^O01 and dials the gateway needs only its profile
// ID in register below.
type adxHL7 struct{}

func init() { register(adxHL7{}, "adx-heme-340-v1") }

// The analyzer dials in for results and worklist queries; it has no push direction.
func (adxHL7) check(d device) error {
	c := d.Connection
	_, _, e := net.SplitHostPort(c.Listen)
	if e != nil || c.Transport != "mllp" || net.ParseIP(c.PeerIP) == nil || d.can("push") {
		return errIdentity
	}
	return nil
}

func (adxHL7) serve(ctx context.Context, a *agent, d device) error { return a.listen(ctx, d) }

// ADX analyzers send a 0x02 heartbeat every 3 s between frames; any byte before a frame's
// VT is dropped, as in the field-tested gateway.
func (adxHL7) heartbeat(b byte) bool { return b != 11 }

var ist = time.FixedZone("+0530", 19800)

// adxEnvelope accepts an ADX MSH; MSH-11 is P (sample/worklist) or Q (QC).
func adxEnvelope(wire []byte) ([]string, error) {
	// The last segment's CR before FS is optional in practice.
	if len(wire) < 6 || len(wire) > maxWire || wire[0] != 11 || !bytes.HasSuffix(wire, []byte{28, 13}) {
		return nil, errEnvelope
	}
	l, _, _ := bytes.Cut(wire[1:], []byte{13})
	h := strings.Split(string(l), "|")
	if len(h) < 12 || h[0] != "MSH" || h[1] != "^~\\&" || h[10] != "P" && h[10] != "Q" || h[11] != "2.3.1" || !sourceToken.MatchString(h[9]) {
		return nil, errEnvelope
	}
	return h, nil
}

// adxMessage builds a reply in the manual's form (section 5.2): MSH-10 echoes
// the analyzer's control ID and MSH-11 its processing ID.
func adxMessage(kind, id, processing string, segments ...string) []byte {
	t := time.Now().In(ist).Format("20060102150405")
	header := fmt.Sprintf("MSH|^~\\&|LIS||||%s||%s|%s|%s|2.3.1||||||UNICODE", t, kind, id, processing)
	return []byte("\x0b" + header + "\r" + strings.Join(segments, "\r") + "\r\x1c\r")
}

func (adxHL7) exchange(ctx context.Context, a *agent, d device, c net.Conn, wire []byte) error {
	h, e := adxEnvelope(wire)
	if e != nil {
		return e
	}
	switch h[8] {
	case "ORU^R01":
		if !d.can("results") {
			return errEnvelope
		}
		code := "AA"
		if e = a.store.capture(d, wire, "mllp_commit"); e != nil {
			code = "AE"
			a.issue(d.ID, "local_custody_failed")
		}
		if w := writeAll(c, adxMessage("ACK^R01", h[9], h[10], "MSA|"+code+"|"+h[9])); w != nil {
			return w
		}
		return e
	case "ORM^O01":
		if h[10] != "P" {
			return errEnvelope
		}
		return a.query(ctx, d, c, wire, h[9])
	}
	return errEnvelope
}

// reply checks the server's ORR^O02 and gives the outage reply.
func (adxHL7) reply(_ []byte, id string) (func([]byte) bool, []byte) {
	valid := func(w []byte) bool {
		h, e := adxEnvelope(w)
		rows := bytes.Split(w, []byte{13})
		if e != nil || h[8] != "ORR^O02" || len(rows) < 4 {
			return false
		}
		msa := strings.Split(string(rows[1]), "|")
		return len(msa) == 3 && msa[0] == "MSA" && (msa[1] == "AA" || msa[1] == "AE") && msa[2] == id
	}
	return valid, adxMessage("ORR^O02", id, "P", "MSA|AE|"+id)
}
