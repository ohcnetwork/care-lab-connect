package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	bolt "go.etcd.io/bbolt"
)

func vectors(t *testing.T, name string) map[string]string {
	t.Helper()
	b, e := os.ReadFile(filepath.Join("..", "tests", "protocol", "vectors", name+".json"))
	if e != nil {
		t.Fatal(e)
	}
	var r map[string]string
	if e = json.Unmarshal(b, &r); e != nil {
		t.Fatal(e)
	}
	return r
}
func storage(t *testing.T) *store {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "state")
	s, e := openStore(dir)
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(func() { s.Close() })
	return s
}
func peer(profile, id string) device {
	if profile == "chem-astm-v1" {
		return device{ID: id, Status: "simulated", Profile: profile, Gateway: gateway{Handler: "astm"}, Capabilities: []string{"results"}, Connection: connection{Transport: "astm-serial", Port: "COM9", Baud: 9600}}
	}
	return device{ID: id, Status: "simulated", Profile: profile, Gateway: gateway{Handler: "hl7-2.5.1"}, Capabilities: []string{"results", "query", "push"}, Connection: connection{Transport: "mllp", Listen: "127.0.0.1:1234", PeerIP: "127.0.0.1", PushAddress: "127.0.0.1:1235"}}
}
func capture(s *store) (receipt, error) {
	it, ok, e := s.next()
	if e != nil || !ok {
		return receipt{}, errBoundary
	}
	var r receipt
	e = json.Unmarshal(it.Body, &r)
	return r, e
}
func TestASTMRestartCustody(t *testing.T) {
	d := peer("chem-astm-v1", "chem")
	v := vectors(t, "chem")
	path := filepath.Join(t.TempDir(), "edge")
	s, e := openStore(path)
	if e != nil {
		t.Fatal(e)
	}
	now := time.Now()
	step := func(msg string, want byte) {
		t.Helper()
		got, e := s.astm(d, []byte(msg), now)
		if got != want || e != nil {
			t.Fatalf("response=%d expected=%d err=%v", got, want, e)
		}
	}
	step("\x05", ack)
	step(v["frame1"], ack)
	s.Close()
	s, e = openStore(path)
	if e != nil {
		t.Fatal(e)
	}
	defer s.Close()
	step(v["frame1"], ack)
	step(v["frame2"][:len(v["frame2"])-4]+"00\r\n", nak)
	step(v["frame2"], ack)
	if _, ok, _ := s.next(); ok {
		t.Fatal("exposed result before EOT")
	}
	step("\x04", 0)
	r, e := capture(s)
	want := "\x05" + v["frame1"] + v["frame2"] + "\x04"
	if e != nil || string(r.Wire) != want || r.Digest != fmt.Sprintf("%x", sha256.Sum256([]byte(want))) {
		t.Fatal("durable receipt differed from accepted frame transcript")
	}
}
func TestASTMInterruptedNeverPromoted(t *testing.T) {
	d := peer("chem-astm-v1", "chem")
	s := storage(t)
	v := vectors(t, "chem")
	now := time.Now()
	for _, msg := range []string{"\x05", v["frame1"], "\x04", "\x05", v["frame1"], v["frame2"]} {
		if _, e := s.astm(d, []byte(msg), now); e != nil {
			t.Fatal(e)
		}
	}
	_, e := s.astm(d, []byte{eot}, now.Add(6*time.Second))
	if e != nil {
		t.Fatal(e)
	}
	if _, ok, _ := s.next(); ok {
		t.Fatal("incomplete/expired session became receipt")
	}
	if e := s.View(func(tx *bolt.Tx) error {
		if tx.Bucket([]byte("interrupted")).Stats().KeyN != 2 {
			return errBoundary
		}
		return nil
	}); e != nil {
		t.Fatal(e)
	}
}
func TestMLLPCustodyAndStorageFault(t *testing.T) {
	for _, fault := range []bool{false, true} {
		d := peer("cbc-hl7-v1", "cbc")
		s := storage(t)
		if fault {
			s.Close()
		}
		a := &agent{store: s, health: map[string]heartbeat{}, active: map[string]int{}}
		c, up := net.Pipe()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- a.session(ctx, d, up) }()
		wire := []byte(vectors(t, "cbc")["result"])
		_ = c.SetDeadline(time.Now().Add(time.Second))
		if _, e := c.Write(wire); e != nil {
			t.Fatal(e)
		}
		ack, e := readMLLP(bufio.NewReader(c))
		if e != nil {
			t.Fatal(e)
		}
		code := "CA"
		if fault {
			code = "CE"
		}
		if !bytes.Contains(ack, []byte("MSA|"+code+"|MSG-031\r")) {
			t.Fatal("incorrect commit evidence")
		}
		if !fault {
			r, e := capture(s)
			if e != nil || !bytes.Equal(r.Wire, wire) {
				t.Fatal("bytes unavailable at custody ACK")
			}
		}
		c.Close()
		cancel()
		<-done
	}
}
func TestUnavailableQuery(t *testing.T) {
	d := peer("cbc-hl7-v1", "cbc")
	s := storage(t)
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Error(w, "outage", 503) }))
	defer api.Close()
	a := &agent{store: s, cfg: settings{Server: api.URL + "/"}, client: api.Client(), health: map[string]heartbeat{}, active: map[string]int{}}
	wire := []byte(vectors(t, "cbc")["query"])
	c, up := net.Pipe()
	done := make(chan error, 1)
	go func() { done <- a.query(context.Background(), d, up, wire, "CTX-02"); up.Close() }()
	reply, e := io.ReadAll(c)
	c.Close()
	if e != nil {
		t.Fatal(e)
	}
	if e = <-done; e != nil {
		t.Fatal(e)
	}
	if !bytes.Contains(reply, []byte("MSA|AE|CTX-02\rQAK|TAG-04|AE\rERR|||207^UNAVAILABLE\r")) {
		t.Fatal("outage encoded as a clinical response")
	}
	if bytes.Contains(reply, []byte("LC-00031")) {
		t.Fatal("failure response included accession")
	}
}
func TestRoundRobinBackoff(t *testing.T) {
	s := storage(t)
	devices := []string{"a", "a", "a", "b"}
	for _, id := range devices {
		if e := s.capture(peer("cbc-hl7-v1", id), []byte("synthetic"), "test"); e != nil {
			t.Fatal(e)
		}
	}
	first, ok, e := s.next()
	if e != nil || !ok || first.DeviceID != "a" {
		t.Fatal("first item")
	}
	if e = s.finish(first, false); e != nil {
		t.Fatal(e)
	}
	second, ok, e := s.next()
	if e != nil || !ok || second.DeviceID != "b" {
		t.Fatal("healthy device starved")
	}
	stats := map[string]*heartbeat{"a": {}, "b": {}}
	if e := s.fillQueue(stats); e != nil || stats["a"].QueueDepth != 3 || stats["b"].QueueDepth != 1 || stats["a"].Oldest == nil {
		t.Fatal("queue telemetry")
	}
}
func TestUncertainAttemptHeldAcrossRestarts(t *testing.T) {
	s := storage(t)
	d := delivery{DeviceID: "cbc", DeliveryID: "delivery1", AttemptID: "attempt1", Revision: 2}
	if ok, e := s.stage(d); e != nil || !ok {
		t.Fatal(e)
	}
	if e := s.recover(); e != nil {
		t.Fatal(e)
	}
	if _, ok, _ := s.waiting("cbc"); !ok {
		t.Fatal("lost unsent staged attempt")
	}
	if e := s.arm(d); e != nil {
		t.Fatal(e)
	}
	if e := s.recover(); e != nil {
		t.Fatal(e)
	}
	if _, ok, _ := s.waiting("cbc"); ok {
		t.Fatal("uncertain order ready for retry")
	}
	if fresh, e := s.stage(d); fresh || e != nil {
		t.Fatal("reused attempt staged")
	}
	it, ok, e := s.next()
	if e != nil || !ok {
		t.Fatal(e)
	}
	var out outcome
	if e = json.Unmarshal(it.Body, &out); e != nil || out.Outcome != "unknown" {
		t.Fatal("missing uncertainty evidence")
	}
}
func TestCorrelationAndScope(t *testing.T) {
	ack := []byte(vectors(t, "cbc")["ack"])
	if v, e := correlated(ack, "ORL^O22", "work-31.2"); e != nil || v != "acknowledged" {
		t.Fatal("ACK mismatch")
	}
	if _, e := correlated(ack, "ORL^O22", "work-31.3"); !errors.Is(e, errIdentity) {
		t.Fatal("superseded ACK accepted")
	}
	d := peer("cbc-hl7-v1", "cbc")
	d.Connection.PushAddress = "127.0.0.2:1255"
	if e := d.validate(); e == nil {
		t.Fatal("unexpected push peer permitted")
	}
	s := storage(t)
	if _, e := newAgent(settings{Server: "http://host/"}, s); e == nil {
		t.Fatal("cleartext network permitted")
	}
	if e := verifyBound(s, "https://tenant-a/"); e != nil {
		t.Fatal(e)
	}
	if e := verifyBound(s, "https://tenant-b/"); e == nil {
		t.Fatal("queue reassigned to another server")
	}
}

func TestOnlyActiveLocalBindingsCanDispatch(t *testing.T) {
	wire := []byte(vectors(t, "cbc")["query"])
	for _, binding := range []struct {
		status string
		paused bool
	}{{"draft", false}, {"simulated", true}, {"future-version", false}} {
		d := peer("cbc-hl7-v1", "cbc")
		d.Status = binding.status
		d.Paused = binding.paused
		a := &agent{health: map[string]heartbeat{}}
		if err := a.push(context.Background(), d); err != nil {
			t.Fatalf("inactive push was polled: %v", err)
		}
		client, edge := net.Pipe()
		done := make(chan error, 1)
		go func() { done <- a.query(context.Background(), d, edge, wire, "CTX-02"); edge.Close() }()
		reply, err := io.ReadAll(client)
		client.Close()
		if err != nil {
			t.Fatal(err)
		}
		if err := <-done; err != nil {
			t.Fatal(err)
		}
		if !bytes.Contains(reply, []byte("QAK|TAG-04|AE\r")) || bytes.Contains(reply, []byte("ZWO|")) {
			t.Fatal("inactive local binding disclosed work")
		}
	}
	unknown := peer("cbc-hl7-v1", "cbc")
	unknown.Gateway.Handler = "hl7-9"
	if e := validateConfig(configuration{Version: 1, Devices: []device{unknown}}); e == nil {
		t.Fatal("unknown handler accepted")
	}
	unknown.Gateway = gateway{Handler: "hl7-2.5.1", Options: []string{"long-msa"}}
	if e := validateConfig(configuration{Version: 1, Devices: []device{unknown}}); e == nil {
		t.Fatal("option unknown to the handler accepted")
	}
	if e := validateConfig(configuration{Version: 2}); e == nil {
		t.Fatal("unknown contract accepted")
	}
}
func TestRotateRejectsOtherGateway(t *testing.T) {
	s := storage(t)
	f := filepath.Join(t.TempDir(), "enroll")
	if e := os.WriteFile(f, []byte("synthetic-one-time"), 0600); e != nil {
		t.Fatal(e)
	}
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(identity{Token: "replacement", GatewayID: "B", Version: 1})
	}))
	defer api.Close()
	prev := identity{Token: "initial", GatewayID: "A", Version: 1}
	if e := s.save("identity", prev); e != nil {
		t.Fatal(e)
	}
	a := agent{store: s, cfg: settings{Server: api.URL + "/", CredentialFile: f}, client: api.Client()}
	if e := a.enroll(context.Background(), true); e == nil {
		t.Fatal("reassigned facility after rotation")
	}
	var saved identity
	if _, e := s.get("identity", &saved); e != nil || saved != prev {
		t.Fatal("lost original custody scope")
	}
	prev.GatewayID = "B"
	if e := s.save("identity", prev); e != nil {
		t.Fatal(e)
	}
	if e := a.enroll(context.Background(), true); e != nil || a.token != "replacement" {
		t.Fatal("same-gateway rotation failed")
	}
}

func TestPartialNativeReplyAndOversizeBound(t *testing.T) {
	v := []byte(vectors(t, "cbc")["ack"])
	for _, fragment := range [][]byte{v[:20], v[:len(v)-1], {12}} {
		got, e := readMLLP(bufio.NewReader(bytes.NewReader(fragment)))
		if e == nil || !bytes.Equal(got, fragment) {
			t.Fatal("lost partial wire evidence")
		}
	}
	oversize := append([]byte{11}, bytes.Repeat([]byte{'A'}, maxWire+100)...)
	got, e := readMLLP(bufio.NewReader(bytes.NewReader(oversize)))
	if e == nil || len(got) != maxWire {
		t.Fatal("oversize diagnostic evidence was not bounded")
	}
	malformed := bytes.Replace(v, []byte{28, 13}, []byte("ZEXTRA|A\r\x1c\r"), 1)
	if _, e := correlated(malformed, "ORL^O22", "work-31.2"); e == nil {
		t.Fatal("unsupported reply accepted")
	}
}
func adxPeer() device {
	return device{ID: "adx", Status: "simulated", Profile: "adx-heme-340-v1", Gateway: gateway{Handler: "hl7-2.3.1"}, Capabilities: []string{"results", "query"}, Connection: connection{Transport: "mllp", Listen: "127.0.0.1:1234", PeerIP: "127.0.0.1"}}
}
func TestADXHeartbeatCustodyAndQC(t *testing.T) {
	for _, tc := range []struct {
		vector, want string
		fault        bool
	}{
		{"result", "|ACK^R01|4|P|2.3.1||||||UNICODE\rMSA|AA|4\r", false},
		{"qc", "|ACK^R01|6|Q|2.3.1||||||UNICODE\rMSA|AA|6\r", false},
		{"result", "MSA|AE|4\r", true},
		{"bare", "MSA|AA|4\r", false},
	} {
		s := storage(t)
		if tc.fault {
			s.Close()
		}
		a := &agent{store: s, health: map[string]heartbeat{}, active: map[string]int{}}
		c, up := net.Pipe()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- a.session(ctx, adxPeer(), up) }()
		wire := []byte(vectors(t, "adx-heme-340")[tc.vector])
		if tc.vector == "bare" {
			// No CR between the last segment and FS.
			wire = []byte(vectors(t, "adx-heme-340")["result"])
			wire = append(wire[:len(wire)-3:len(wire)-3], 28, 13)
		}
		_ = c.SetDeadline(time.Now().Add(time.Second))
		if _, e := c.Write(append([]byte{2, 2}, wire...)); e != nil {
			t.Fatal(e)
		}
		ack, e := readMLLP(bufio.NewReader(c))
		if e != nil || !bytes.Contains(ack, []byte(tc.want)) {
			t.Fatalf("%s: ack %q, %v", tc.vector, ack, e)
		}
		if !tc.fault {
			if r, e := capture(s); e != nil || !bytes.Equal(r.Wire, wire) {
				t.Fatal("heartbeat bytes leaked into custody")
			}
		}
		c.Close()
		cancel()
		<-done
	}
}
func TestADXUnavailableQuery(t *testing.T) {
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Error(w, "outage", 503) }))
	defer api.Close()
	a := &agent{store: storage(t), cfg: settings{Server: api.URL + "/"}, client: api.Client(), health: map[string]heartbeat{}, active: map[string]int{}}
	c, up := net.Pipe()
	done := make(chan error, 1)
	go func() { done <- a.session(context.Background(), adxPeer(), up) }()
	_ = c.SetDeadline(time.Now().Add(6 * time.Second))
	if _, e := c.Write([]byte(vectors(t, "adx-heme-340")["query"])); e != nil {
		t.Fatal(e)
	}
	reply, e := readMLLP(bufio.NewReader(c))
	c.Close()
	<-done
	if e != nil || !bytes.Contains(reply, []byte("|ORR^O02|7|P|2.3.1|")) || !bytes.HasSuffix(reply, []byte("\rMSA|AE|7\r\x1c\r")) || bytes.Contains(reply, []byte("1960")) {
		t.Fatalf("outage reply %q, %v", reply, e)
	}
}
func TestADXRejectsPush(t *testing.T) {
	d := adxPeer()
	if d.validate() != nil {
		t.Fatal("valid 340 binding rejected")
	}
	d.Capabilities = append(d.Capabilities, "push")
	d.Connection.PushAddress = "127.0.0.1:1235"
	if d.validate() == nil {
		t.Fatal("340 has no push direction")
	}
}
func TestADXAutochemAckAndQueryNotFound(t *testing.T) {
	d := adxPeer()
	d.Profile, d.Capabilities = "adx-autochem-200-v1", []string{"results"}
	d.Gateway.Options = []string{"long-msa", "qry-q02-not-found"}
	for _, tc := range []struct{ vector, want string }{
		{"result", "|ACK^R01|1|P|2.3.1||||||UNICODE\rMSA|AA|1|Message Accepted|||0\r"},
		{"qc", "MSA|AA|2|Message Accepted|||0\r"},
		{"query", "|QCK^Q02|4|P|2.3.1||||||UNICODE\rMSA|AA|4|Message Accepted|||0\rERR|0\rQAK|SR|NF\r\x1c\r"},
	} {
		a := &agent{store: storage(t), health: map[string]heartbeat{}, active: map[string]int{}}
		c, up := net.Pipe()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- a.session(ctx, d, up) }()
		_ = c.SetDeadline(time.Now().Add(time.Second))
		if _, e := c.Write([]byte(vectors(t, "adx-autochem-200")[tc.vector])); e != nil {
			t.Fatal(e)
		}
		reply, e := readMLLP(bufio.NewReader(c))
		if e != nil || !bytes.Contains(reply, []byte(tc.want)) {
			t.Fatalf("%s: reply %q, %v", tc.vector, reply, e)
		}
		c.Close()
		cancel()
		<-done
	}
}
func TestListenerReportsBlockedPortRefusedPeerAndTiming(t *testing.T) {
	held, e := net.Listen("tcp", "127.0.0.1:0")
	if e != nil {
		t.Fatal(e)
	}
	defer held.Close()
	a := &agent{store: storage(t), health: map[string]heartbeat{}, active: map[string]int{}}
	d := peer("cbc-hl7-v1", "cbc")
	d.Connection.Listen = held.Addr().String()
	if e := a.listen(context.Background(), d); !errors.Is(e, errListen) || a.health["cbc"].LastError != "port_in_use" {
		t.Fatalf("blocked port not reported: %v %q", e, a.health["cbc"].LastError)
	}
	held.Close()
	d.Connection.PeerIP = "192.0.2.10"
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.listen(ctx, d) }()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && a.stat("cbc").RefusedPeer == "" {
		if c, e := net.Dial("tcp", d.Connection.Listen); e == nil {
			c.Close()
		}
		time.Sleep(20 * time.Millisecond)
	}
	if h := a.stat("cbc"); h.RefusedPeer != "127.0.0.1" || !h.Listening {
		t.Fatalf("refused peer not reported: %+v", h)
	}
	cancel()
	<-done
	// The refusal clears once the right address connects.
	d.Connection.PeerIP = "127.0.0.1"
	ctx, cancel = context.WithCancel(context.Background())
	go func() { done <- a.listen(ctx, d) }()
	deadline = time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && a.stat("cbc").RefusedPeer != "" {
		if c, e := net.Dial("tcp", d.Connection.Listen); e == nil {
			c.Close()
		}
		time.Sleep(20 * time.Millisecond)
	}
	if h := a.stat("cbc"); h.RefusedPeer != "" {
		t.Fatalf("old refusal still reported: %+v", h)
	}
	cancel()
	<-done
	if a.stat("cbc").Listening {
		t.Fatal("listener still reported after stop")
	}
	// A session records how long the gateway took to answer.
	c, up := net.Pipe()
	go func() { _ = a.session(context.Background(), peer("cbc-hl7-v1", "cbc"), up) }()
	_ = c.SetDeadline(time.Now().Add(time.Second))
	if _, e := c.Write([]byte(vectors(t, "cbc")["result"])); e != nil {
		t.Fatal(e)
	}
	if _, e := readMLLP(bufio.NewReader(c)); e != nil {
		t.Fatal(e)
	}
	c.Close()
	for time.Now().Before(deadline) && a.stat("cbc").MaxResponseMS == 0 {
		time.Sleep(10 * time.Millisecond)
	}
	if a.stat("cbc").MaxResponseMS < 1 {
		t.Fatal("response time not measured")
	}
}
func (a *agent) stat(id string) heartbeat {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.health[id]
}
func TestStartsWithConfigCachedByOlderGateway(t *testing.T) {
	s := storage(t)
	if e := s.save("identity", identity{Token: "t", GatewayID: "A", Version: 1}); e != nil {
		t.Fatal(e)
	}
	old := peer("cbc-hl7-v1", "cbc")
	old.Gateway = gateway{}
	if e := s.save("config", configuration{Version: 1, Devices: []device{old}}); e != nil {
		t.Fatal(e)
	}
	served := make(chan struct{}, 1)
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/config/" {
			json.NewEncoder(w).Encode(configuration{Version: 1})
			select {
			case served <- struct{}{}:
			default:
			}
			return
		}
		w.Write([]byte("{}"))
	}))
	defer api.Close()
	a, e := newAgent(settings{Server: api.URL + "/", PollMS: 100}, s)
	if e != nil {
		t.Fatal(e)
	}
	a.client = api.Client()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- a.run(ctx) }()
	select {
	case <-served:
	case e := <-done:
		t.Fatalf("refused to start: %v", e)
	case <-time.After(5 * time.Second):
		t.Fatal("never asked the server for its configuration")
	}
	time.Sleep(300 * time.Millisecond)
	cancel()
	<-done
	var saved configuration
	if _, e := s.get("config", &saved); e != nil || saved.Version != 1 || len(saved.Devices) != 0 {
		t.Fatalf("server configuration not saved: %+v %v", saved, e)
	}
}
