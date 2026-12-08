package main

import (
	"context"
	"fmt"
	"net"
)

// A driver serves one protocol family on the gateway. Each family lives in its own file and
// registers its profile IDs from init(). The shared code (listener, serial loop, custody,
// uploads, push) looks the family up here and never switches on profile IDs.
type driver interface {
	// check validates a device binding for this family.
	check(d device) error
	// serve receives from the machine until ctx ends or the link fails.
	serve(ctx context.Context, a *agent, d device) error
}

// An mllpDriver is an HL7 family over MLLP: the shared listener and session frame the
// messages, and the family handles each one.
type mllpDriver interface {
	driver
	// exchange handles one framed inbound message and writes any reply to c.
	exchange(ctx context.Context, a *agent, d device, c net.Conn, wire []byte) error
	// reply checks the server's worklist answer to the query in wire (control ID id) and
	// gives the outage reply; a nil check means the query itself is invalid.
	reply(wire []byte, id string) (func([]byte) bool, []byte)
}

// A heartbeater sends keep-alive bytes between MLLP frames; the session drops them.
type heartbeater interface {
	heartbeat(b byte) bool
}

var drivers = map[string]driver{}

func register(g driver, profiles ...string) {
	for _, p := range profiles {
		if _, taken := drivers[p]; taken {
			panic(fmt.Sprintf("profile %s registered twice", p))
		}
		drivers[p] = g
	}
}

func (d device) driver() (driver, bool) {
	g, ok := drivers[d.Profile]
	return g, ok
}
