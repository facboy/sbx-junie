package main

import (
	"bufio"
	"encoding/json"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func testServer(t *testing.T, instancesDir string) (string, string) {
	t.Helper()
	secret := strings.Repeat("a", 64)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })

	srv := &bridgeServer{
		instancesDir: instancesDir,
		secret:       []byte(secret),
		logger:       log.New(io.Discard, "", 0),
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go srv.handleConn(c)
		}
	}()
	return ln.Addr().String(), secret
}

func TestHealthAuth(t *testing.T) {
	addr, secret := testServer(t, t.TempDir())

	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.WriteString(conn, "WIN-BRIDGE 1 health "+secret+"\n")
	line, err := bufio.NewReader(conn).ReadString('\n')
	_ = conn.Close()
	if err != nil || line != "WIN-BRIDGE 1 ok 1\n" {
		t.Fatalf("expected ok 1, got %q (%v)", line, err)
	}

	badConn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.WriteString(badConn, "WIN-BRIDGE 1 health "+strings.Repeat("b", 64)+"\n")
	badLine, err := bufio.NewReader(badConn).ReadString('\n')
	_ = badConn.Close()
	if err == nil || badLine != "" {
		t.Fatalf("expected silent close on bad secret, got %q (%v)", badLine, err)
	}
}

func TestInstancesListing(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "100.json"), []byte(`{"project_path":"//wsl.localhost/Ubuntu/home/u/p","port":65003}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "bad.json"), []byte(`{not json`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "ignore.txt"), []byte(`{}`), 0o600); err != nil {
		t.Fatal(err)
	}

	addr, secret := testServer(t, dir)
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_, _ = io.WriteString(conn, "WIN-BRIDGE 1 instances "+secret+"\n")
	line, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	const prefix = "WIN-BRIDGE 1 instances "
	if !strings.HasPrefix(line, prefix) {
		t.Fatalf("unexpected reply: %q", line)
	}
	var got []instanceEntry
	if err := json.Unmarshal([]byte(strings.TrimPrefix(line, prefix)), &got); err != nil {
		t.Fatal(err)
	}
	if len(got) != 1 || got[0].Name != "100.json" || got[0].MtimeNs == 0 {
		t.Fatalf("unexpected entries: %+v", got)
	}

	// Missing directory returns empty array.
	addr2, secret2 := testServer(t, filepath.Join(t.TempDir(), "missing"))
	conn2, err := net.Dial("tcp", addr2)
	if err != nil {
		t.Fatal(err)
	}
	defer conn2.Close()
	_, _ = io.WriteString(conn2, "WIN-BRIDGE 1 instances "+secret2+"\n")
	line2, err := bufio.NewReader(conn2).ReadString('\n')
	if err != nil || line2 != "WIN-BRIDGE 1 instances []\n" {
		t.Fatalf("expected empty list, got %q (%v)", line2, err)
	}
}

func TestPairSpliceAndTraversalRejection(t *testing.T) {
	dir := t.TempDir()
	sockPath := filepath.Join(t.TempDir(), "pair.sock")
	unixLn, err := net.Listen("unix", sockPath)
	if err != nil {
		t.Fatal(err)
	}
	defer unixLn.Close()
	go func() {
		c, err := unixLn.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		line, err := bufio.NewReader(c).ReadString('\n')
		if err == nil && strings.Contains(line, "client") {
			_, _ = io.WriteString(c, `{"status":"allowed","token":"tok-123"}`+"\n")
		}
	}()

	instJSON, _ := json.Marshal(map[string]any{
		"project_path": "//wsl.localhost/Ubuntu/home/u/p",
		"port":         65003,
		"pair_socket":  sockPath,
	})
	if err := os.WriteFile(filepath.Join(dir, "100.json"), instJSON, 0o600); err != nil {
		t.Fatal(err)
	}

	addr, secret := testServer(t, dir)

	// Valid pair splice.
	conn, err := net.Dial("tcp", addr)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.WriteString(conn, "WIN-BRIDGE 1 pair "+secret+" 100.json\n")
	r := bufio.NewReader(conn)
	status, err := r.ReadString('\n')
	if err != nil || status != "WIN-BRIDGE 1 ok\n" {
		t.Fatalf("expected ok, got %q (%v)", status, err)
	}
	_, _ = io.WriteString(conn, `{"client":"jb-ide-relayd"}`+"\n")
	reply, err := r.ReadString('\n')
	_ = conn.Close()
	if err != nil || !strings.Contains(reply, "tok-123") {
		t.Fatalf("expected token reply, got %q (%v)", reply, err)
	}

	// Traversal attempts are rejected.
	for _, bad := range []string{"../evil.json", "a/b.json", `foo\bar.json`, "notjson.txt"} {
		c, err := net.Dial("tcp", addr)
		if err != nil {
			t.Fatal(err)
		}
		_, _ = io.WriteString(c, "WIN-BRIDGE 1 pair "+secret+" "+bad+"\n")
		line, err := bufio.NewReader(c).ReadString('\n')
		_ = c.Close()
		if err != nil || !strings.HasPrefix(line, "WIN-BRIDGE 1 err ") {
			t.Fatalf("expected err for %q, got %q (%v)", bad, line, err)
		}
	}
}

func TestSecretAutoCreation(t *testing.T) {
	t.Setenv("JB_IDE_WIN_BRIDGE_SECRET", "")
	secretPath := filepath.Join(t.TempDir(), "sub", "win-bridge.secret")
	logger := log.New(io.Discard, "", 0)

	secret, err := loadOrCreateSecret(secretPath, logger)
	if err != nil {
		t.Fatal(err)
	}
	if !isValidSecret(string(secret)) {
		t.Fatalf("invalid generated secret: %q", string(secret))
	}
	loaded, err := loadOrCreateSecret(secretPath, logger)
	if err != nil || string(loaded) != string(secret) {
		t.Fatalf("reloaded secret mismatch: %q vs %q (%v)", string(loaded), string(secret), err)
	}
}

func TestConnectionLimit(t *testing.T) {
	srv := &bridgeServer{
		instancesDir: t.TempDir(),
		secret:       []byte(strings.Repeat("a", 64)),
		logger:       log.New(io.Discard, "", 0),
		sem:          make(chan struct{}, 1),
	}
	srv.sem <- struct{}{}
	c1, c2 := net.Pipe()
	defer c2.Close()
	if srv.serveConn(c1) {
		t.Fatal("expected serveConn to reject when semaphore is full")
	}
	buf := make([]byte, 1)
	if _, err := c2.Read(buf); err == nil {
		t.Fatal("expected rejected connection to be closed")
	}
	<-srv.sem
}
