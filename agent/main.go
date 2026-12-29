package main

import (
	"context"
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"
)

var releaseVersion = "dev"

// localClock stamps each log line with the PC's local time and its UTC offset.
type localClock struct{ io.Writer }

func (w localClock) Write(p []byte) (int, error) {
	_, e := w.Writer.Write(append([]byte(time.Now().Format("2006/01/02 15:04:05 -0700 ")), p...))
	return len(p), e
}

func main() {
	log.SetFlags(0)
	log.SetOutput(localClock{os.Stderr})
	if len(os.Args) == 2 && os.Args[1] == "version" {
		fmt.Printf("labconnect-agent release %s contract 1\n", releaseVersion)
		return
	}
	if len(os.Args) < 2 || (os.Args[1] != "run" && os.Args[1] != "service" && os.Args[1] != "rotate") {
		log.Fatal("usage: labconnect-agent run|service|rotate -config PATH, or version")
	}
	f := flag.NewFlagSet("labconnect-agent", flag.ExitOnError)
	path := f.String("config", "", "private agent configuration file")
	_ = f.Parse(os.Args[2:])
	if *path == "" {
		log.Fatal("config path required")
	}
	var e error
	if os.Args[1] == "service" {
		e = serviceRun(*path)
	} else {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		e = fromConfig(ctx, *path, os.Args[1] == "rotate")
		stop()
	}
	if e != nil {
		log.Printf("startup_or_runtime_failure: %v", e)
		os.Exit(1)
	}
}
