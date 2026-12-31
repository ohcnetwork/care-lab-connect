package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"sync"
	"time"
)

type agent struct {
	cfg    settings
	store  *store
	client *http.Client
	token  string
	mu     sync.Mutex
	health map[string]heartbeat
	active map[string]int
}

func newAgent(cfg settings, s *store) (*agent, error) {
	u, e := url.Parse(cfg.Server)
	if e != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || !strings.HasSuffix(u.Path, "/") {
		return nil, errors.New("https server with trailing slash required")
	}
	if cfg.PollMS == 0 {
		cfg.PollMS = 2000
	}
	if cfg.PollMS < 100 || cfg.PollMS > 60000 {
		return nil, errors.New("poll_ms outside 100..60000")
	}
	pool, e := x509.SystemCertPool()
	if e != nil {
		return nil, e
	}
	if cfg.CAFile != "" {
		pem, e := os.ReadFile(cfg.CAFile)
		if e != nil {
			return nil, e
		}
		if !pool.AppendCertsFromPEM(pem) {
			return nil, errors.New("invalid CA bundle")
		}
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: pool}
	client := &http.Client{Transport: transport, Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	if e := verifyBound(s, cfg.Server); e != nil {
		return nil, e
	}
	return &agent{cfg: cfg, store: s, client: client, health: make(map[string]heartbeat), active: make(map[string]int)}, nil
}

type callError struct{ status int }

func (e callError) Error() string { return fmt.Sprintf("gateway HTTP status %d", e.status) }
func (a *agent) api(ctx context.Context, route string, payload, response any) error {
	body, e := json.Marshal(payload)
	if e != nil {
		return e
	}
	req, e := http.NewRequestWithContext(ctx, "POST", a.cfg.Server+route+"/", bytes.NewReader(body))
	if e != nil {
		return e
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-LabConnect-Version", "1")
	if a.token != "" {
		req.Header.Set("Authorization", "Bearer "+a.token)
	}
	res, e := a.client.Do(req)
	if e != nil {
		return errors.New("gateway connection unavailable")
	}
	defer res.Body.Close()
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		return callError{res.StatusCode}
	}
	wire, e := io.ReadAll(io.LimitReader(res.Body, 2*maxWire+1))
	if e != nil || len(wire) > 2*maxWire {
		return errBoundary
	}
	if e = json.Unmarshal(wire, response); e != nil {
		return errors.New("invalid gateway JSON response")
	}
	return nil
}

type identity struct {
	Token     string `json:"token"`
	GatewayID string `json:"gateway_id"`
	Version   int    `json:"contract_version"`
}

func (a *agent) enroll(ctx context.Context, rotate bool) error {
	var saved identity
	ok, e := a.store.get("identity", &saved)
	if e != nil {
		return e
	}
	if rotate && !ok {
		return errors.New("rotation requires an enrolled gateway")
	}
	if !ok || rotate {
		secret, e := os.ReadFile(a.cfg.CredentialFile)
		if e != nil {
			return errors.New("enrollment credential unavailable")
		}
		if len(secret) > 4096 || len(bytes.TrimSpace(secret)) == 0 {
			return errors.New("invalid enrollment credential")
		}
		var renewed identity
		if e = a.api(ctx, "enroll", map[string]string{"credential": strings.TrimSpace(string(secret))}, &renewed); e != nil {
			return e
		}
		if renewed.Token == "" || renewed.GatewayID == "" || renewed.Version != 1 {
			return errors.New("incompatible gateway identity")
		}
		if ok && saved.GatewayID != renewed.GatewayID {
			return errors.New("rotation credential belongs to a different gateway")
		}
		if e = a.store.save("identity", renewed); e != nil {
			return e
		}
		saved = renewed
	}
	if saved.Token == "" || saved.GatewayID == "" || saved.Version != 1 {
		return errors.New("incompatible stored identity")
	}
	a.token = saved.Token
	return nil
}
func (a *agent) connected(id string, on bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if on {
		a.active[id]++
	} else {
		a.active[id]--
	}
	h := a.health[id]
	h.ID = id
	h.Connected = a.active[id] > 0
	a.health[id] = h
}

// update edits one device's reported health under the agent lock.
func (a *agent) update(id string, f func(h *heartbeat)) {
	a.mu.Lock()
	defer a.mu.Unlock()
	h := a.health[id]
	h.ID = id
	f(&h)
	a.health[id] = h
}
func (a *agent) seen(id string) {
	now := time.Now().UTC()
	a.mu.Lock()
	defer a.mu.Unlock()
	h := a.health[id]
	h.ID = id
	h.LastMessageAt = &now
	a.health[id] = h
}
func (a *agent) issue(id, code string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	h := a.health[id]
	h.ID = id
	if h.LastError != code {
		log.Printf("device_status=%s", code)
	}
	h.LastError = code
	a.health[id] = h
}
func (a *agent) stats() ([]heartbeat, error) {
	a.mu.Lock()
	stats := map[string]*heartbeat{}
	for k, v := range a.health {
		h := v
		stats[k] = &h
	}
	a.mu.Unlock()
	if e := a.store.fillQueue(stats); e != nil {
		return nil, e
	}
	status := make([]heartbeat, 0, len(stats))
	for _, h := range stats {
		status = append(status, *h)
	}
	sort.Slice(status, func(i, j int) bool { return status[i].ID < status[j].ID })
	return status, nil
}
func sleep(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}
func (a *agent) upload(ctx context.Context) {
	for ctx.Err() == nil {
		it, ok, e := a.store.next()
		if e != nil {
			log.Print("queue_read_failed")
			sleep(ctx, time.Second)
			continue
		}
		if !ok {
			sleep(ctx, 50*time.Millisecond)
			continue
		}
		var reply struct {
			ID     string `json:"receipt_id"`
			Status string `json:"status"`
		}
		e = a.api(ctx, it.Route, it.Body, &reply)
		if e == nil && it.Route == "receipt" && (reply.ID == "" || reply.Status == "") {
			e = errBoundary
		}
		if e != nil {
			a.issue(it.DeviceID, "gateway_delivery_pending")
		}
		if e = a.store.finish(it, e == nil); e != nil {
			log.Print("queue_commit_failed")
			sleep(ctx, time.Second)
		}
	}
}

type running struct {
	cfg    device
	cancel context.CancelFunc
	done   chan struct{}
}

func (a *agent) start(ctx context.Context, d device) running {
	ctx, cancel := context.WithCancel(ctx)
	r := running{d, cancel, make(chan struct{})}
	// A new binding starts with a clean report; the old peer, port or timing no longer apply.
	a.update(d.ID, func(h *heartbeat) {
		h.LastError, h.RefusedPeer, h.MaxResponseMS, h.Listening, h.Program = "", "", 0, false, ""
	})
	go func() {
		defer close(r.done)
		var group sync.WaitGroup
		if d.can("push") && d.active() {
			group.Add(1)
			go func() {
				defer group.Done()
				for ctx.Err() == nil {
					if e := a.push(ctx, d); e != nil && ctx.Err() == nil {
						a.issue(d.ID, "push_pending")
					}
					sleep(ctx, time.Duration(a.cfg.PollMS)*time.Millisecond)
				}
			}()
		}
		if d.can("results") || d.can("query") {
			for ctx.Err() == nil {
				var e error
				if g, ok := d.driver(); ok {
					e = g.serve(ctx, a, d)
				}
				if ctx.Err() != nil {
					break
				}
				if !errors.Is(e, errListen) {
					a.issue(d.ID, "check_instrument_connection")
				}
				sleep(ctx, time.Second)
			}
		}
		group.Wait()
	}()
	return r
}
func validateConfig(cfg configuration) error {
	if cfg.Version != 1 {
		return errors.New("unsupported contract version")
	}
	ids := map[string]bool{}
	bindings := map[string]bool{}
	for _, d := range cfg.Devices {
		if e := d.validate(); e != nil {
			return e
		}
		binding := d.Connection.Listen + d.Connection.Port
		if ids[d.ID] || bindings[binding] {
			return errIdentity
		}
		ids[d.ID] = true
		bindings[binding] = true
	}
	return nil
}
func (a *agent) apply(ctx context.Context, cfg configuration, current map[string]running) {
	next := map[string]device{}
	for _, d := range cfg.Devices {
		next[d.ID] = d
	}
	for id, r := range current {
		if d, ok := next[id]; !ok || !reflect.DeepEqual(r.cfg, d) {
			r.cancel()
			<-r.done
			delete(current, id)
			if !ok {
				a.mu.Lock()
				delete(a.health, id)
				delete(a.active, id)
				a.mu.Unlock()
			}
		}
	}
	for id, d := range next {
		if _, ok := current[id]; !ok {
			current[id] = a.start(ctx, d)
		}
	}
}
func (a *agent) run(ctx context.Context) error {
	if e := a.enroll(ctx, false); e != nil {
		return e
	}
	if e := a.store.recover(); e != nil {
		return e
	}
	ctx, cancel := context.WithCancel(ctx)
	devices := map[string]running{}
	var group sync.WaitGroup
	defer func() {
		cancel()
		for _, r := range devices {
			r.cancel()
			<-r.done
		}
		group.Wait()
		a.client.CloseIdleConnections()
	}()
	var cached configuration
	if ok, e := a.store.get("config", &cached); e != nil {
		return e
	} else if ok {
		if validateConfig(cached) == nil {
			a.apply(ctx, cached, devices)
		} else {
			// A list cached by an older gateway may not validate here; wait for the server's.
			cached = configuration{}
		}
	}
	group.Add(1)
	go func() { defer group.Done(); a.upload(ctx) }()
	lastState := ""
	for ctx.Err() == nil {
		for id, r := range devices {
			if path := r.cfg.Connection.Program; path != "" {
				state := programState(path)
				a.update(id, func(h *heartbeat) { h.Program = state })
			}
		}
		stats, e := a.stats()
		if e != nil {
			return e
		}
		var updated configuration
		e = a.api(ctx, "config", map[string]any{"devices": stats}, &updated)
		state := "gateway_offline"
		if e == nil {
			state = "incompatible_configuration"
			if e = validateConfig(updated); e == nil {
				if !reflect.DeepEqual(cached, updated) {
					if e = a.store.save("config", updated); e != nil {
						return e
					}
					cached = updated
				}
				a.apply(ctx, updated, devices)
				state = "configuration_current"
			} else {
				// A reachable authority supplied an unusable binding; close stale sockets.
				empty := configuration{Version: 1}
				if e := a.store.save("config", empty); e != nil {
					return e
				}
				cached = empty
				a.apply(ctx, empty, devices)
			}
		}
		if lastState != state {
			log.Print(state)
			lastState = state
		}
		sleep(ctx, time.Duration(a.cfg.PollMS)*time.Millisecond)
	}
	return nil
}
func runConfig(ctx context.Context, path string) error { return fromConfig(ctx, path, false) }
func fromConfig(ctx context.Context, path string, rotate bool) error {
	f, e := os.Open(path)
	if e != nil {
		return e
	}
	defer f.Close()
	var cfg settings
	dec := json.NewDecoder(io.LimitReader(f, 65536))
	dec.DisallowUnknownFields()
	if e = dec.Decode(&cfg); e != nil {
		return errors.New("invalid configuration file")
	}
	if !filepath.IsAbs(cfg.StateDir) {
		return errors.New("state_dir must be absolute")
	}
	s, e := openStore(cfg.StateDir)
	if e != nil {
		return e
	}
	defer s.Close()
	a, e := newAgent(cfg, s)
	if e != nil {
		return e
	}
	if rotate {
		return a.enroll(ctx, true)
	}
	return a.run(ctx)
}
