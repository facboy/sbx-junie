package main

import (
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	defaultAddr     = "127.0.0.1:27184"
	exConfig        = 78
	preamblePrefix  = "WIN-BRIDGE 1 "
	maxPreamble     = 512
	preambleTimeout = 10 * time.Second
	dialTimeout     = 5 * time.Second
	idleTimeout     = 600 * time.Second
	secretHexLen    = 64
	maxConnections  = 64
)

type instanceEntry struct {
	Name    string         `json:"name"`
	Mtime   float64        `json:"mtime"`
	MtimeNs int64          `json:"mtime_ns"`
	Info    map[string]any `json:"info"`
}

type bridgeServer struct {
	instancesDir string
	secret       []byte
	logger       *log.Logger
	authOnce     sync.Once
	sem          chan struct{}
}

func isValidSecret(s string) bool {
	if len(s) != secretHexLen {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')) {
			return false
		}
	}
	return true
}

func loadOrCreateSecret(secretFile string, logger *log.Logger) ([]byte, error) {
	if env := strings.TrimSpace(os.Getenv("JB_IDE_WIN_BRIDGE_SECRET")); env != "" {
		if !isValidSecret(env) {
			return nil, fmt.Errorf("JB_IDE_WIN_BRIDGE_SECRET must be a %d-char hex string", secretHexLen)
		}
		return []byte(strings.ToLower(env)), nil
	}
	data, err := os.ReadFile(secretFile)
	if err == nil {
		secret := strings.TrimSpace(string(data))
		if !isValidSecret(secret) {
			return nil, fmt.Errorf("%s must contain a %d-char hex secret", secretFile, secretHexLen)
		}
		return []byte(strings.ToLower(secret)), nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	raw := make([]byte, secretHexLen/2)
	if _, err := rand.Read(raw); err != nil {
		return nil, err
	}
	secret := hex.EncodeToString(raw)
	dir := filepath.Dir(secretFile)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	if err := os.WriteFile(secretFile, []byte(secret+"\n"), 0o600); err != nil {
		return nil, err
	}
	logger.Printf("win-bridge: generated secret at %s; copy it to WSL2 ~/.config/agent-sbx/win-bridge.secret", secretFile)
	return []byte(secret), nil
}

func readPreamble(conn net.Conn) (string, bool) {
	if err := conn.SetReadDeadline(time.Now().Add(preambleTimeout)); err != nil {
		return "", false
	}
	defer func() {
		_ = conn.SetReadDeadline(time.Time{})
	}()

	buf := make([]byte, 0, 128)
	one := make([]byte, 1)
	for len(buf) < maxPreamble {
		n, err := conn.Read(one)
		if n == 1 {
			if one[0] == '\n' {
				line := strings.TrimSuffix(string(buf), "\r")
				if !strings.HasPrefix(line, preamblePrefix) {
					return "", false
				}
				return line[len(preamblePrefix):], true
			}
			buf = append(buf, one[0])
		}
		if err != nil {
			return "", false
		}
	}
	return "", false
}

func safeInstanceFilename(name string) bool {
	if name == "" || name == "." || name == ".." {
		return false
	}
	if strings.ContainsAny(name, `/\`) {
		return false
	}
	if filepath.Base(name) != name {
		return false
	}
	return strings.HasSuffix(name, ".json")
}

func (s *bridgeServer) checkSecret(candidate string) bool {
	if len(candidate) != len(s.secret) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(strings.ToLower(candidate)), s.secret) == 1
}

func (s *bridgeServer) collectInstances() []instanceEntry {
	entries, err := os.ReadDir(s.instancesDir)
	if err != nil {
		return []instanceEntry{}
	}
	sort.Slice(entries, func(i, j int) bool {
		return entries[i].Name() < entries[j].Name()
	})
	out := make([]instanceEntry, 0, len(entries))
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		fullPath := filepath.Join(s.instancesDir, entry.Name())
		fi, err := os.Stat(fullPath)
		if err != nil || !fi.Mode().IsRegular() {
			continue
		}
		raw, err := os.ReadFile(fullPath)
		if err != nil {
			continue
		}
		var info map[string]any
		if err := json.Unmarshal(raw, &info); err != nil || info == nil {
			continue
		}
		ns := fi.ModTime().UnixNano()
		out = append(out, instanceEntry{
			Name:    entry.Name(),
			Mtime:   float64(ns) / 1e9,
			MtimeNs: ns,
			Info:    info,
		})
	}
	return out
}

func (s *bridgeServer) pairSocketFor(filename string) (string, error) {
	if !safeInstanceFilename(filename) {
		return "", errors.New("invalid instance filename")
	}
	raw, err := os.ReadFile(filepath.Join(s.instancesDir, filename))
	if err != nil {
		return "", err
	}
	var info map[string]any
	if err := json.Unmarshal(raw, &info); err != nil {
		return "", err
	}
	sockPath, _ := info["pair_socket"].(string)
	if sockPath == "" {
		return "", errors.New("no pair_socket in instance file")
	}
	return sockPath, nil
}

func spliceConns(client, upstream net.Conn) {
	defer client.Close()
	defer upstream.Close()

	closeWrite := func(c net.Conn) {
		if cw, ok := c.(interface{ CloseWrite() error }); ok {
			_ = cw.CloseWrite()
		}
	}

	var wg sync.WaitGroup
	wg.Add(2)
	copyDir := func(dst, src net.Conn) {
		defer wg.Done()
		buf := make([]byte, 32*1024)
		for {
			_ = src.SetReadDeadline(time.Now().Add(idleTimeout))
			n, err := src.Read(buf)
			if n > 0 {
				_ = dst.SetWriteDeadline(time.Now().Add(idleTimeout))
				if _, werr := dst.Write(buf[:n]); werr != nil {
					return
				}
			}
			if err != nil {
				if errors.Is(err, io.EOF) {
					closeWrite(dst)
				}
				return
			}
		}
	}
	go copyDir(upstream, client)
	go copyDir(client, upstream)
	wg.Wait()
}

func (s *bridgeServer) serveConn(conn net.Conn) bool {
	if s.sem != nil {
		select {
		case s.sem <- struct{}{}:
		default:
			_ = conn.Close()
			s.logger.Printf("win-bridge: connection limit (%d) reached", cap(s.sem))
			return false
		}
	}
	go func() {
		if s.sem != nil {
			defer func() { <-s.sem }()
		}
		s.handleConn(conn)
	}()
	return true
}

func (s *bridgeServer) handleConn(conn net.Conn) {
	payload, ok := readPreamble(conn)
	if !ok {
		_ = conn.Close()
		return
	}
	parts := strings.SplitN(payload, " ", 3)
	cmd := parts[0]
	switch cmd {
	case "health":
		if len(parts) != 2 || !s.checkSecret(parts[1]) {
			s.authOnce.Do(func() { s.logger.Printf("win-bridge: rejected unauthorized preamble") })
			_ = conn.Close()
			return
		}
		_, _ = io.WriteString(conn, "WIN-BRIDGE 1 ok 1\n")
		_ = conn.Close()
	case "instances":
		if len(parts) != 2 || !s.checkSecret(parts[1]) {
			s.authOnce.Do(func() { s.logger.Printf("win-bridge: rejected unauthorized preamble") })
			_ = conn.Close()
			return
		}
		data, err := json.Marshal(s.collectInstances())
		if err != nil {
			_, _ = io.WriteString(conn, "WIN-BRIDGE 1 err marshal failed\n")
			_ = conn.Close()
			return
		}
		_, _ = conn.Write(append([]byte("WIN-BRIDGE 1 instances "), append(data, '\n')...))
		_ = conn.Close()
	case "pair":
		if len(parts) != 3 || !s.checkSecret(parts[1]) {
			s.authOnce.Do(func() { s.logger.Printf("win-bridge: rejected unauthorized preamble") })
			_ = conn.Close()
			return
		}
		sockPath, err := s.pairSocketFor(parts[2])
		if err != nil {
			_, _ = fmt.Fprintf(conn, "WIN-BRIDGE 1 err %s\n", err)
			_ = conn.Close()
			return
		}
		upstream, err := net.DialTimeout("unix", sockPath, dialTimeout)
		if err != nil {
			_, _ = fmt.Fprintf(conn, "WIN-BRIDGE 1 err %s\n", err)
			_ = conn.Close()
			return
		}
		if _, err := io.WriteString(conn, "WIN-BRIDGE 1 ok\n"); err != nil {
			_ = upstream.Close()
			_ = conn.Close()
			return
		}
		spliceConns(conn, upstream)
	default:
		_ = conn.Close()
	}
}

func run(args []string, logger *log.Logger) int {
	home, err := os.UserHomeDir()
	if err != nil {
		logger.Printf("win-bridge: cannot determine home dir: %v", err)
		return 1
	}
	fs := flag.NewFlagSet("jb-ide-win-bridge", flag.ContinueOnError)
	fs.SetOutput(logger.Writer())
	addr := fs.String("addr", defaultAddr, "TCP address to listen on")
	instancesDir := fs.String("instances", filepath.Join(home, ".junie", "instances"), "IDE instances directory")
	secretFile := fs.String("secret-file", filepath.Join(home, ".config", "agent-sbx", "win-bridge.secret"), "64-char hex secret file")
	logPath := fs.String("log", "", "optional log file path")
	if err := fs.Parse(args); err != nil {
		return exConfig
	}

	if *logPath != "" {
		f, err := os.OpenFile(*logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
		if err != nil {
			logger.Printf("win-bridge: cannot open log %s: %v", *logPath, err)
			return exConfig
		}
		defer f.Close()
		logger.SetOutput(f)
	}

	secret, err := loadOrCreateSecret(*secretFile, logger)
	if err != nil {
		logger.Printf("win-bridge: bad secret configuration: %v", err)
		return exConfig
	}

	ln, err := net.Listen("tcp", *addr)
	if err != nil {
		logger.Printf("win-bridge: cannot listen on %s: %v", *addr, err)
		return 1
	}
	defer ln.Close()
	logger.Printf("win-bridge: listening on %s, instances %s", ln.Addr().String(), *instancesDir)

	srv := &bridgeServer{
		instancesDir: *instancesDir,
		secret:       secret,
		logger:       logger,
		sem:          make(chan struct{}, maxConnections),
	}
	for {
		conn, err := ln.Accept()
		if err != nil {
			continue
		}
		srv.serveConn(conn)
	}
}

func main() {
	logger := log.New(os.Stderr, "", log.LstdFlags)
	os.Exit(run(os.Args[1:], logger))
}
