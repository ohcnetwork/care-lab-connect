package main

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"

	bolt "go.etcd.io/bbolt"
)

var buckets = []string{"settings", "pending", "device_queue", "staged", "history", "assembly", "interrupted"}

type store struct {
	*bolt.DB
	selectMu   sync.Mutex
	lastDevice string
}

func openStore(dir string) (*store, error) {
	if e := os.MkdirAll(dir, 0700); e != nil {
		return nil, e
	}
	if e := privateDir(dir); e != nil {
		return nil, e
	}
	db, e := bolt.Open(filepath.Join(dir, "edge.db"), 0600, &bolt.Options{Timeout: time.Second})
	if e != nil {
		return nil, e
	}
	s := &store{DB: db}
	e = s.Update(func(tx *bolt.Tx) error {
		for _, name := range buckets {
			if _, e := tx.CreateBucketIfNotExists([]byte(name)); e != nil {
				return e
			}
		}
		// Upgrade the initial FIFO index in the same transaction as its replacement.
		if tx.Bucket([]byte("schedule")) != nil {
			if err := tx.Bucket([]byte("pending")).ForEach(func(_, raw []byte) error {
				var it item
				if err := json.Unmarshal(raw, &it); err != nil {
					return err
				}
				return schedule(tx, it)
			}); err != nil {
				return err
			}
			return tx.DeleteBucket([]byte("schedule"))
		}
		return nil
	})
	if e != nil {
		db.Close()
		return nil, e
	}
	return s, nil
}
func uid() string {
	var b [16]byte
	if _, e := rand.Read(b[:]); e != nil {
		panic("system entropy unavailable")
	}
	b[6] = b[6]&15 | 64
	b[8] = b[8]&63 | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:])
}
func value(tx *bolt.Tx, bucket, key string, dst any) (bool, error) {
	b := tx.Bucket([]byte(bucket)).Get([]byte(key))
	if b == nil {
		return false, nil
	}
	return true, json.Unmarshal(b, dst)
}
func put(tx *bolt.Tx, bucket, key string, v any) error {
	data, e := json.Marshal(v)
	if e != nil {
		return e
	}
	return tx.Bucket([]byte(bucket)).Put([]byte(key), data)
}
func (s *store) get(key string, dst any) (ok bool, e error) {
	e = s.View(func(tx *bolt.Tx) error { var err error; ok, err = value(tx, "settings", key, dst); return err })
	return
}
func (s *store) save(key string, v any) error {
	return s.Update(func(tx *bolt.Tx) error { return put(tx, "settings", key, v) })
}

type item struct {
	ID, DeviceID, Route string
	Body                json.RawMessage
	Created             time.Time
	Due                 int64
	Failures            int
}

func makeItem(deviceID, route string, v any) (item, error) {
	raw, e := json.Marshal(v)
	now := time.Now().UTC()
	return item{ID: uid(), DeviceID: deviceID, Route: route, Body: raw, Created: now, Due: now.UnixNano()}, e
}
func indexKey(it item) []byte {
	k := make([]byte, 8+len(it.ID))
	binary.BigEndian.PutUint64(k, uint64(it.Due))
	copy(k[8:], it.ID)
	return k
}
func enqueue(tx *bolt.Tx, it item) error {
	if err := put(tx, "pending", it.ID, it); err != nil {
		return err
	}
	return schedule(tx, it)
}
func schedule(tx *bolt.Tx, it item) error {
	q, e := tx.Bucket([]byte("device_queue")).CreateBucketIfNotExists([]byte(it.DeviceID))
	if e != nil {
		return e
	}
	var created [8]byte
	binary.BigEndian.PutUint64(created[:], uint64(it.Created.UnixNano()))
	return q.Put(indexKey(it), created[:])
}
func addReceipt(tx *bolt.Tx, d device, wire []byte, boundary string) error {
	h := sha256.Sum256(wire)
	r := receipt{d.ID, d.Profile, uid(), time.Now().UTC(), hex.EncodeToString(h[:]), wire, map[string]any{"boundary": boundary, "transport": d.Connection.Transport, "commissioning": d.Status == "draft"}}
	it, e := makeItem(d.ID, "receipt", r)
	if e != nil {
		return e
	}
	return enqueue(tx, it)
}
func (s *store) capture(d device, wire []byte, boundary string) error {
	return s.Update(func(tx *bolt.Tx) error { return addReceipt(tx, d, wire, boundary) })
}
func (s *store) next() (it item, found bool, e error) {
	s.selectMu.Lock()
	defer s.selectMu.Unlock()
	e = s.View(func(tx *bolt.Tx) error {
		queues := tx.Bucket([]byte("device_queue"))
		devices := queues.Cursor()
		key, _ := devices.Seek([]byte(s.lastDevice))
		if key != nil && string(key) == s.lastDevice {
			key, _ = devices.Next()
		}
		if key == nil {
			key, _ = devices.First()
		}
		if key == nil {
			return nil
		}
		first := string(key)
		now := uint64(time.Now().UnixNano())
		for {
			due, _ := queues.Bucket(key).Cursor().First()
			if due != nil && binary.BigEndian.Uint64(due) <= now {
				s.lastDevice = string(key)
				var err error
				found, err = value(tx, "pending", string(due[8:]), &it)
				return err
			}
			key, _ = devices.Next()
			if key == nil {
				key, _ = devices.First()
			}
			if string(key) == first {
				return nil
			}
		}
	})
	return
}
func (s *store) finish(it item, delivered bool) error {
	return s.Update(func(tx *bolt.Tx) error {
		q := tx.Bucket([]byte("device_queue")).Bucket([]byte(it.DeviceID))
		if q == nil {
			return errIdentity
		}
		if e := q.Delete(indexKey(it)); e != nil {
			return e
		}
		if delivered {
			return tx.Bucket([]byte("pending")).Delete([]byte(it.ID))
		}
		it.Failures++
		it.Due = time.Now().Add(time.Duration(1<<min(it.Failures-1, 6)) * time.Second).UnixNano()
		return enqueue(tx, it)
	})
}

// Staging and an unresolved attempt survive a crash independently of the network.
// A history entry for an existing attempt always prevents automatic re-transmission.
func (s *store) stage(d delivery) (bool, error) {
	if d.AttemptID == "" || d.DeliveryID == "" || d.DeviceID == "" {
		return false, errIdentity
	}
	fresh := false
	e := s.Update(func(tx *bolt.Tx) error {
		for _, bucket := range []string{"staged", "history"} {
			if tx.Bucket([]byte(bucket)).Get([]byte(d.AttemptID)) != nil {
				return nil
			}
		}
		fresh = true
		return put(tx, "staged", d.AttemptID, d)
	})
	return fresh, e
}
func closeAttempt(tx *bolt.Tx, d delivery, status string, reply []byte) error {
	if tx.Bucket([]byte("staged")).Get([]byte(d.AttemptID)) == nil {
		return nil
	}
	if status != "" {
		it, e := makeItem(d.DeviceID, "outcome", outcome{DeviceID: d.DeviceID, AttemptID: d.AttemptID, Outcome: status, Response: reply, Transmission: d.Transmission})
		if e != nil {
			return e
		}
		if e = enqueue(tx, it); e != nil {
			return e
		}
	}
	if e := put(tx, "history", d.AttemptID, map[string]any{"closed": time.Now().UTC(), "outcome": status, "transmission": d.Transmission}); e != nil {
		return e
	}
	return tx.Bucket([]byte("staged")).Delete([]byte(d.AttemptID))
}
func (s *store) closeAttempt(d delivery, status string, reply []byte) error {
	return s.Update(func(tx *bolt.Tx) error { return closeAttempt(tx, d, status, reply) })
}
func (s *store) recover() error {
	return s.Update(func(tx *bolt.Tx) error {
		var list []delivery
		e := tx.Bucket([]byte("staged")).ForEach(func(_, v []byte) error {
			var d delivery
			if e := json.Unmarshal(v, &d); e != nil {
				return e
			}
			if d.Armed {
				list = append(list, d)
			}
			return nil
		})
		if e != nil {
			return e
		}
		for _, d := range list {
			if e := closeAttempt(tx, d, "unknown", nil); e != nil {
				return e
			}
		}
		return nil
	})
}

type heartbeat struct {
	ID            string     `json:"id"`
	Connected     bool       `json:"connected"`
	LastMessageAt *time.Time `json:"last_message_at"`
	QueueDepth    int        `json:"queue_depth"`
	Oldest        *time.Time `json:"oldest_pending_at"`
	LastError     string     `json:"last_error"`
	Listening     bool       `json:"listening"`
	RefusedPeer   string     `json:"refused_peer,omitempty"`
	MaxResponseMS int        `json:"max_response_ms,omitempty"`
	Program       string     `json:"program,omitempty"`
}

func (s *store) fillQueue(h map[string]*heartbeat) error {
	return s.View(func(tx *bolt.Tx) error {
		queues := tx.Bucket([]byte("device_queue"))
		for id, stat := range h {
			q := queues.Bucket([]byte(id))
			if q == nil {
				continue
			}
			err := q.ForEach(func(_, created []byte) error {
				t := time.Unix(0, int64(binary.BigEndian.Uint64(created))).UTC()
				stat.QueueDepth++
				if stat.Oldest == nil || t.Before(*stat.Oldest) {
					stat.Oldest = &t
				}
				return nil
			})
			if err != nil {
				return err
			}
		}
		return nil
	})
}
func verifyBound(s *store, server string) error {
	var prior string
	ok, e := s.get("server", &prior)
	if e != nil {
		return e
	}
	if ok && !bytes.Equal([]byte(prior), []byte(server)) {
		return errors.New("state belongs to another server")
	}
	return s.save("server", server)
}
func (s *store) waiting(deviceID string) (d delivery, ok bool, err error) {
	err = s.View(func(tx *bolt.Tx) error {
		return tx.Bucket([]byte("staged")).ForEach(func(_, v []byte) error {
			if ok {
				return nil
			}
			var candidate delivery
			if e := json.Unmarshal(v, &candidate); e != nil {
				return e
			}
			if !candidate.Armed && candidate.DeviceID == deviceID {
				d, ok = candidate, true
			}
			return nil
		})
	})
	return
}
func (s *store) arm(d delivery) error {
	d.Armed = true
	return s.Update(func(tx *bolt.Tx) error {
		if tx.Bucket([]byte("staged")).Get([]byte(d.AttemptID)) == nil {
			return errIdentity
		}
		return put(tx, "staged", d.AttemptID, d)
	})
}
