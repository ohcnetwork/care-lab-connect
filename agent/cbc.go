package main

import (
	"bytes"
	"context"
	"net"
	"strings"
)

// OHC synthetic CBC reference: HL7 v2.5.1 over MLLP. The analyzer dials in for results
// (ORU^R01) and worklist queries (QBP^Q11 -> RSP^K11); the gateway dials it for push.
type cbcHL7 struct{}

func init() { register(cbcHL7{}, "cbc-hl7-v1") }

func (cbcHL7) check(d device) error {
	c := d.Connection
	_, _, e := net.SplitHostPort(c.Listen)
	if e != nil || c.Transport != "mllp" || net.ParseIP(c.PeerIP) == nil {
		return errIdentity
	}
	if d.can("push") {
		host, _, e := net.SplitHostPort(c.PushAddress)
		if e != nil || !net.ParseIP(host).Equal(net.ParseIP(c.PeerIP)) {
			return errIdentity
		}
	}
	return nil
}

func (cbcHL7) serve(ctx context.Context, a *agent, d device) error { return a.listen(ctx, d) }

func (cbcHL7) exchange(ctx context.Context, a *agent, d device, c net.Conn, wire []byte) error {
	h, e := envelope(wire)
	if e != nil {
		return e
	}
	switch h[8] {
	case "ORU^R01":
		if h[14] != "AL" || h[15] != "NE" || !d.can("results") {
			return errEnvelope
		}
		code := "CA"
		if e = a.store.capture(d, wire, "mllp_commit"); e != nil {
			code = "CE"
			a.issue(d.ID, "local_custody_failed")
		}
		if w := writeAll(c, controlMessage("ACK^R01", h[9], "MSA|"+code+"|"+h[9])); w != nil {
			return w
		}
		return e
	case "QBP^Q11":
		if h[14] != "NE" || h[15] != "AL" {
			return errEnvelope
		}
		return a.query(ctx, d, c, wire, h[9])
	}
	return errEnvelope
}

func (cbcHL7) reply(wire []byte, id string) (func([]byte) bool, []byte) {
	q := qid(wire)
	if q == "" {
		return nil, nil
	}
	valid := func(w []byte) bool {
		if _, e := correlated(w, "RSP^K11", id); e != nil {
			return false
		}
		rows := bytes.Split(w, []byte{13})
		if len(rows) < 4 {
			return false
		}
		qak := strings.Split(string(rows[2]), "|")
		return len(qak) == 3 && qak[0] == "QAK" && qak[1] == q
	}
	return valid, controlMessage("RSP^K11", id, "MSA|AE|"+id, "QAK|"+q+"|AE", "ERR|||207^UNAVAILABLE")
}
