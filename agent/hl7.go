package main

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

var errListen = errors.New("cannot listen on the instrument port")

// listenIssue names the usual site fault: another program (often the vendor LIS) holds the port.
func listenIssue(e error) string {
	var n syscall.Errno
	// 10048 and 10013 are Windows' WSAEADDRINUSE and WSAEACCES (port reserved or held).
	if errors.As(e, &n) && (n == syscall.EADDRINUSE || n == 10048 || n == 10013) {
		return "port_in_use"
	}
	return "listen_failed"
}

var errEnvelope = errors.New("invalid message envelope")
var sourceToken = regexp.MustCompile(`^[A-Za-z0-9_.:/-]{1,96}$`)

func readMLLP(r *bufio.Reader) ([]byte, error) {
	start, e := r.ReadByte()
	if e != nil {
		return nil, e
	}
	if start != 11 {
		return []byte{start}, errEnvelope
	}
	wire := []byte{11}
	for {
		chunk, e := r.ReadSlice(28)
		if len(wire)+len(chunk)+1 > maxWire {
			return append(wire, chunk[:min(len(chunk), maxWire-len(wire))]...), errEnvelope
		}
		wire = append(wire, chunk...)
		if errors.Is(e, bufio.ErrBufferFull) {
			continue
		}
		if e != nil {
			return wire, e
		}
		break
	}
	end, e := r.ReadByte()
	if e != nil {
		return wire, e
	}
	if end != 13 {
		return append(wire, end), errEnvelope
	}
	return append(wire, end), nil
}
func envelope(wire []byte) ([]string, error) {
	if len(wire) < 6 || len(wire) > maxWire || wire[0] != 11 || !bytes.HasSuffix(wire, []byte{13, 28, 13}) {
		return nil, errEnvelope
	}
	l, _, _ := bytes.Cut(wire[1:], []byte{13})
	h := strings.Split(string(l), "|")
	if len(h) != 16 || h[0] != "MSH" || h[1] != "^~\\&" || h[10] != "P" || h[11] != "2.5.1" || !sourceToken.MatchString(h[9]) {
		return nil, errEnvelope
	}
	return h, nil
}
func controlMessage(kind, id string, segments ...string) []byte {
	t := time.Now().UTC().Format("20060102150405-0700")
	header := fmt.Sprintf("MSH|^~\\&|CARE|LAB|CBC|LAB|%s||%s|%s|P|2.5.1|||NE|NE", t, kind, id)
	return []byte("\x0b" + header + "\r" + strings.Join(segments, "\r") + "\r\x1c\r")
}
func qid(wire []byte) string {
	rows := bytes.Split(wire, []byte{13})
	if len(rows) != 4 {
		return ""
	}
	parts := strings.Split(string(rows[1]), "|")
	if len(parts) != 4 || parts[0] != "QPD" || parts[1] != "LC-WORK" || !sourceToken.MatchString(parts[2]) {
		return ""
	}
	return parts[2]
}
func correlated(wire []byte, kind, control string) (string, error) {
	h, e := envelope(wire)
	if e != nil || h[8] != kind || h[14] != "NE" || h[15] != "NE" {
		return "", errEnvelope
	}
	rows := bytes.Split(wire, []byte{13})
	if len(rows) < 4 || kind == "ORL^O22" && len(rows) != 4 {
		return "", errEnvelope
	}
	msa := strings.Split(string(rows[1]), "|")
	if len(msa) != 3 || msa[0] != "MSA" || msa[2] != control {
		return "", errIdentity
	}
	switch msa[1] {
	case "AA":
		return "acknowledged", nil
	case "AR", "AE":
		return "rejected", nil
	}
	return "", errEnvelope
}
func (a *agent) query(ctx context.Context, d device, c net.Conn, wire []byte, id string) error {
	g, ok := d.driver()
	m, mllp := g.(mllpDriver)
	if !ok || !mllp {
		return errBoundary
	}
	valid, outage := m.reply(wire, id)
	if valid == nil {
		return errEnvelope
	}
	tctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	var answer struct {
		Wire       []byte     `json:"wire_b64"`
		Deliveries []delivery `json:"deliveries"`
	}
	var e error
	if !d.active() || !d.can("query") {
		e = errBoundary
	} else {
		e = a.api(tctx, "query", map[string]any{"device_id": d.ID, "wire_b64": wire}, &answer)
	}
	if e != nil || !valid(answer.Wire) {
		a.issue(d.ID, "query_unavailable")
		return writeAll(c, outage)
	}
	var active []delivery
	for _, item := range answer.Deliveries {
		item.DeviceID = d.ID
		item.Armed = true
		fresh, e := a.store.stage(item)
		if e != nil {
			for _, s := range active {
				_ = a.store.closeAttempt(s, "unknown", nil)
			}
			return e
		}
		if fresh {
			active = append(active, item)
		}
	}
	count, e := writeCount(c, answer.Wire)
	evidence := transmission{ByteCount: count, ExpectedBytes: len(answer.Wire), ACKClass: "complete"}
	status := "sent"
	if e != nil {
		status = "unknown"
		evidence.ACKClass = "partial_write"
	}
	for _, item := range active {
		item.Transmission = &evidence
		if err := a.store.closeAttempt(item, status, nil); err != nil {
			return err
		}
	}
	return e
}
func (a *agent) session(ctx context.Context, d device, c net.Conn) error {
	defer c.Close()
	g, ok := d.driver()
	m, mllp := g.(mllpDriver)
	if !ok || !mllp {
		return errBoundary
	}
	stop := context.AfterFunc(ctx, func() { _ = c.Close() })
	defer stop()
	a.connected(d.ID, true)
	defer a.connected(d.ID, false)
	r := bufio.NewReader(c)
	for ctx.Err() == nil {
		c.SetReadDeadline(time.Time{})
		p, e := r.Peek(1)
		if e != nil {
			return e
		}
		if h, ok := m.(heartbeater); ok && h.heartbeat(p[0]) {
			_, _ = r.Discard(1)
			continue
		}
		c.SetReadDeadline(time.Now().Add(responseTimeout))
		wire, e := readMLLP(r)
		if e != nil {
			return e
		}
		c.SetWriteDeadline(time.Now().Add(responseTimeout))
		began := time.Now()
		if e := m.exchange(ctx, a, d, c, wire); e != nil {
			return e
		}
		took := int(time.Since(began).Milliseconds()) + 1
		a.update(d.ID, func(h *heartbeat) { h.MaxResponseMS = max(h.MaxResponseMS, took) })
		a.seen(d.ID)
	}
	return ctx.Err()
}
func (a *agent) listen(ctx context.Context, d device) error { return a.accept(ctx, d, a.session) }

// accept listens on the binding's port and hands each connection from its peer to handle.
func (a *agent) accept(ctx context.Context, d device, handle func(context.Context, device, net.Conn) error) error {
	var lc net.ListenConfig
	ln, e := lc.Listen(ctx, "tcp", d.Connection.Listen)
	if e != nil {
		a.issue(d.ID, listenIssue(e))
		return fmt.Errorf("%w: %v", errListen, e)
	}
	defer ln.Close()
	a.update(d.ID, func(h *heartbeat) { h.Listening = true })
	defer a.update(d.ID, func(h *heartbeat) { h.Listening = false })
	stop := context.AfterFunc(ctx, func() { _ = ln.Close() })
	defer stop()
	var group sync.WaitGroup
	defer group.Wait()
	// Shared workstations may reconnect while a previous idle socket remains open.
	slots := make(chan struct{}, 8)
	for {
		c, e := ln.Accept()
		if e != nil {
			return e
		}
		addr, ok := c.RemoteAddr().(*net.TCPAddr)
		if !ok || !addr.IP.Equal(net.ParseIP(d.Connection.PeerIP)) {
			c.Close()
			a.issue(d.ID, "unexpected_peer")
			if ok {
				a.update(d.ID, func(h *heartbeat) { h.RefusedPeer = addr.IP.String() })
			}
			continue
		}
		// The right address got through, so an earlier refusal is no longer the cause of silence.
		a.update(d.ID, func(h *heartbeat) { h.RefusedPeer = "" })
		select {
		case slots <- struct{}{}:
		default:
			c.Close()
			continue
		}
		group.Add(1)
		go func() {
			defer group.Done()
			defer func() { <-slots }()
			err := handle(ctx, d, c)
			if err != nil && !errors.Is(err, io.EOF) && ctx.Err() == nil {
				a.issue(d.ID, "inbound_exchange_failed")
			}
		}()
	}
}
func (a *agent) push(ctx context.Context, d device) error {
	if !d.active() || !d.can("push") {
		return nil
	}
	task, ok, e := a.store.waiting(d.ID)
	if e != nil {
		return e
	}
	if !ok {
		var poll struct {
			Task *delivery `json:"assignment"`
		}
		if e := a.api(ctx, "lease", map[string]string{"device_id": d.ID}, &poll); e != nil {
			return e
		}
		if poll.Task == nil {
			return nil
		}
		task = *poll.Task
		task.DeviceID = d.ID
		task.Armed = false
		fresh, e := a.store.stage(task)
		if e != nil || !fresh {
			return e
		}
	}
	dialer := net.Dialer{Timeout: responseTimeout}
	c, e := dialer.DialContext(ctx, "tcp", d.Connection.PushAddress)
	if e != nil {
		return e
	}
	defer c.Close()
	stop := context.AfterFunc(ctx, func() { _ = c.Close() })
	defer stop()
	var check struct {
		Authorized bool   `json:"authorized"`
		Wire       []byte `json:"wire_b64"`
	}
	if e = a.api(ctx, "confirm", map[string]string{"device_id": d.ID, "attempt_id": task.AttemptID}, &check); e != nil {
		return e
	}
	if !check.Authorized {
		return a.store.closeAttempt(task, "", nil)
	}
	if len(check.Wire) > 0 {
		task.Wire = check.Wire
	}
	h, e := envelope(task.Wire)
	if e != nil || h[8] != "OML^O21" || h[14] != "NE" || h[15] != "AL" {
		return a.store.closeAttempt(task, "unknown", nil)
	}
	if e = a.store.arm(task); e != nil {
		return e
	}
	c.SetDeadline(time.Now().Add(responseTimeout))
	var reply []byte
	status := "unknown"
	count, e := writeCount(c, task.Wire)
	task.Transmission = &transmission{ByteCount: count, ExpectedBytes: len(task.Wire), ACKClass: "partial_write"}
	if e == nil {
		task.Transmission.ACKClass = "no_ack"
		reply, e = readMLLP(bufio.NewReader(c))
		if len(reply) > 0 {
			task.Transmission.ACKClass = "invalid_ack"
		}
		if e == nil {
			if val, err := correlated(reply, "ORL^O22", h[9]); err == nil {
				status = val
				task.Transmission.ACKClass = "complete"
			}
		}
	}

	if status == "unknown" {
		a.issue(d.ID, "push_outcome_unknown")
	} else {
		a.seen(d.ID)
	}
	return a.store.closeAttempt(task, status, reply)
}
