package main

import "context"

// OHC synthetic chemistry reference: ASTM E1381/E1394 over serial at 9600 8N1, results only.
type chemASTM struct{}

func init() { register(chemASTM{}, "chem-astm-v1") }

func (chemASTM) check(d device) error {
	c := d.Connection
	if c.Transport != "astm-serial" || c.Port == "" || c.Baud != 9600 || d.can("query") || d.can("push") {
		return errIdentity
	}
	return nil
}

func (chemASTM) serve(ctx context.Context, a *agent, d device) error { return a.serialLoop(ctx, d) }
