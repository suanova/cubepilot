// Package supervisor implements the agent-pod-side runtime supervisor: it
// pulls the resolved agent config from the platform internal API, renders
// domain skills into the OpenClaw workspace as skills, and manages the
// OpenClaw gateway process. The gateway reloads its own config. The supervisor
// respawns the child after a crash or platform CA rotation, preserving the Pod.
// It is the "agent supervisor" of the final architecture: CRDs declare -> operator
// resolves -> supervisor renders -> OpenClaw executes.
//
// The gateway config (LLM providers / model allowlist) is rendered by the
// operator into the openclaw-config Secret and pulled by the supervisor from
// the internal API (GET /internal/gateway/config) into openclaw's default
// config path; the gateway watches that file and reloads it itself.
// This is how providers are added/edited post-install without touching Pods or
// scripts/setup.sh.
package supervisor

import (
	_ "embed"

	"bytes"
	"context"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"

	"github.com/suanova/cubepilot/internal/instructions"
	"github.com/suanova/cubepilot/internal/k8s"
	"github.com/suanova/cubepilot/internal/resolver"
	"github.com/suanova/cubepilot/internal/skill"
)

// Config carries the supervisor's own configuration (from env).
type Config struct {
	// APIURL is the platform internal API base URL, e.g.
	// http://cubepilot-api.<the Pod's namespace>.svc:8080. The supervisor polls
	// {APIURL}/internal/agents/{User}/config for the resolved config.
	//
	// Required: it is supplied by the agent Pod (k8s.APIURLEnv, namespace-
	// relative via k8s.PodNamespaceEnv) because the chart installs into any
	// namespace. There is deliberately no built-in default -- a hardcoded one
	// would point installs at a namespace they do not own (issue #172).
	APIURL string
	// User is the instance owner whose config this supervisor serves.
	User string
	// Workspace is the OpenClaw workspace directory (skills land in
	// Workspace/skills/<name>/SKILL.md).
	Workspace string
	// GatewayCmd is the OpenClaw gateway command (argv[0] + args).
	GatewayCmd []string
	// PollInterval is how often the resolved config is re-fetched.
	PollInterval time.Duration
	// ConfigPath is the gateway config file (openclaw.json) the supervisor
	// renders from the internal API; the gateway reads it from openclaw's
	// default path and reloads it itself. Empty disables the pull.
	ConfigPath string
	// CredentialsPath is the keys.json the supervisor writes (model apiKeys read
	// from the credential Secrets) for the gateway's file secret provider.
	// Empty disables the credential sync.
	CredentialsPath string
	// ExtraCACertsPath names the projected CA bundle Node reads at startup.
	ExtraCACertsPath string
	// LogLevel is the verbosity handed to client-go through klog. 0 emits V(0)
	// and every error; level 8 is client-go's request/response body dump,
	// which prints whole objects -- Secret bodies included.
	LogLevel int
}

// LoadFromEnv builds a Config from the environment with sane defaults.
func LoadFromEnv() Config {
	return Config{
		APIURL:           os.Getenv(k8s.APIURLEnv),
		User:             os.Getenv("CUBEPILOT_AGENT_USER"),
		Workspace:        getenv("CUBEPILOT_WORKSPACE", "/home/node/.openclaw/workspace"),
		GatewayCmd:       []string{"node", "dist/index.js", "gateway", "--bind", "lan", "--port", "18789"},
		PollInterval:     10 * time.Second,
		ConfigPath:       getenv("OPENCLAW_CONFIG_PATH", "/home/node/.openclaw/openclaw.json"),
		CredentialsPath:  getenv("CUBEPILOT_CREDENTIALS_PATH", k8s.CredentialsPath),
		ExtraCACertsPath: os.Getenv(k8s.NodeExtraCACertsEnv),
		LogLevel:         getInt("CUBEPILOT_LOG_LEVEL", 0),
	}
}

func getenv(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func getInt(key string, def int) int {
	v := os.Getenv(key)
	if v == "" {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		return def
	}
	return n
}

// SystemPrompt markers: the supervisor owns only the section of AGENTS.md
// between these two markers (the embedded persona followed by the resolved
// instructions); the rest of the file is preserved verbatim. OpenClaw re-reads
// the workspace bootstrap files each run, so a write here is seen next turn.
const (
	// agentsFileName is the OpenClaw workspace bootstrap file that carries the
	// managed block (the first file in OpenClaw's canonical workspace bootstrap
	// set, re-read from disk at the start of each run).
	agentsFileName = "AGENTS.md"

	systemPromptStart = instructions.ManagedStart
	systemPromptEnd   = instructions.ManagedEnd
	// systemPromptHeader prefixes the managed instructions inside the markers.
	systemPromptHeader = "## User-configured instructions"
)

// personaText is the platform's operating conventions; it is embedded rather than
// seeded because the managed block is the only part of AGENTS.md the platform owns.
//
//go:embed persona.md
var personaText string

// skillMarker marks a skill directory as one the supervisor rendered.
const skillMarker = ".cubepilot.json"

// skillMarkerFile is the marker's on-disk shape.
type skillMarkerFile struct {
	Skill    string `json:"skill"`
	Revision string `json:"revision"`
	Tree     string `json:"tree"`
}

// skillExpectation is what this process last installed for one skill: the
// resolved identity it came from and the tree hash of the content it wrote.
type skillExpectation struct {
	identity string
	tree     string
}

// skillIdentity is the resolved artifact identity a skill's content came from. The
// expectation is keyed by it, not by name, so a new revision -- or the same one
// served under a different path or digest -- re-fetches.
func skillIdentity(rs resolver.ResolvedSkill) string {
	return rs.Revision + "\x00" + rs.Path + "\x00" + rs.Sha256
}

// markerPresent reports whether a skill directory still carries the supervisor's
// ownership marker. Only its presence is read, never its value: the file is writable
// by the agent, so a value read back is a claim, not evidence -- and absence is drift.
func markerPresent(dir string) bool {
	_, err := os.Stat(filepath.Join(dir, skillMarker))
	return err == nil
}

// Supervisor manages the OpenClaw gateway process and keeps the workspace
// skills in sync with the resolved agent config.
type Supervisor struct {
	cfg     Config
	http    *http.Client
	mu      sync.Mutex
	current string // last applied config revision

	// expectations records what this process installed for each skill, keyed by
	// name. Touched by the poll goroutine (syncSkills runs under s.mu) and tests.
	expectations map[string]skillExpectation

	cmdMu    sync.Mutex
	cmd      *exec.Cmd
	waitCh   chan error        // receives the gateway child's Wait result when it exits
	caDigest [sha256.Size]byte // bundle present at the last successful start

	// lastCfg is the most recently fetched resolved config (for the credential
	// sync). Only touched by Run.
	lastCfg *resolver.ResolvedAgentConfig

	// credential key delivery (design §6): the supervisor reads the model
	// credential Secrets and writes keys.json into the pod's emptyDir for the
	// gateway's file secret provider.
	k8s          kubernetes.Interface
	ns           string
	lastKeysHash string

	// devicePaired records that the platform's device has been approved for
	// this gateway (issue #20). Set by ensureDevicePaired; read/written only by
	// the Run goroutine.
	devicePaired bool
}

// New returns a Supervisor for the given config.
func New(cfg Config) *Supervisor {
	return &Supervisor{
		cfg:          cfg,
		http:         &http.Client{Timeout: 15 * time.Second},
		expectations: map[string]skillExpectation{},
	}
}

// Run is the supervisor main loop: wait for the initial config, start the
// gateway, then poll the resolved config and write rendered skills + gateway
// config. The gateway owns its own reload: its config reloader watches
// openclaw.json (chokidar) and re-scans workspace skills, so the supervisor
// never restarts the gateway for a config change. It does respawn the gateway
// if the child process crashes (the operator only re-creates Failed pods, so
// a dead gateway inside a live supervisor would otherwise wedge the pod
// NotReady forever), and stops the gateway on shutdown.
func (s *Supervisor) Run(ctx context.Context) error {
	if s.cfg.User == "" {
		return fmt.Errorf("CUBEPILOT_AGENT_USER is required")
	}
	// Fail fast rather than retry an URL-less poll forever: without this the
	// Pod sits Running/0 Ready with only a repeating log line to show for it
	// (issue #172).
	if s.cfg.APIURL == "" {
		return fmt.Errorf("%s is required (the agent Pod sets it from %s)", k8s.APIURLEnv, k8s.PodNamespaceEnv)
	}
	// The gateway refuses to boot without a valid openclaw.json
	// (gateway.mode=local), so wait for the resolved config and the rendered
	// gateway config to apply before starting it. Booting earlier would leave
	// the gateway permanently unready.
	if err := s.waitForInitialConfig(ctx); err != nil {
		return err
	}
	// Write the credential keys before the gateway boots so its file secret
	// provider can resolve model apiKeys on the first LLM call.
	if err := s.syncCredentials(ctx, s.lastCfg); err != nil {
		log.Printf("supervisor: credential sync at boot: %v", err)
	}
	if err := s.ensureGateway(ctx); err != nil {
		return fmt.Errorf("start gateway: %w", err)
	}

	ticker := time.NewTicker(s.cfg.PollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			s.stopGateway()
			return ctx.Err()
		case <-ticker.C:
			// Crash recovery: the gateway child exited unexpectedly -> respawn.
			// Config changes never trigger this; the gateway reloads itself.
			select {
			case werr := <-s.waitCh:
				log.Printf("supervisor: gateway exited (%v); respawning", werr)
				s.cmd = nil // drop the dead child so a failed start retries next tick
			default:
			}
			if err := s.ensureGateway(ctx); err != nil {
				log.Printf("supervisor: ensure gateway: %v (retrying next poll)", err)
			}
			changed, err := s.poll(ctx)
			if err != nil {
				log.Printf("supervisor: poll: %v", err)
			}
			// Refresh credential keys before writing openclaw.json so the
			// gateway never sees a ref to a missing key (new model / rotation).
			if err := s.syncCredentials(ctx, s.lastCfg); err != nil {
				log.Printf("supervisor: credential sync: %v", err)
			}
			// Pull the rendered gateway config so provider/model allowlist
			// changes apply without waiting on the kubelet Secret-volume sync.
			gcChanged, gcerr := s.refreshGatewayConfig(ctx)
			if gcerr != nil {
				log.Printf("supervisor: refresh gateway config: %v", gcerr)
			}
			// Gateway device (issue #20): once, approve the platform's operator
			// device for this gateway over the loopback admin path so its
			// network WS can connect. No-op when the platform serves no device
			// key or it is already paired.
			s.ensureDevicePaired(ctx)
			// The gateway reloads itself: its config reloader watches
			// openclaw.json, so writing the updated files is sufficient.
			if changed || gcChanged {
				log.Printf("supervisor: config updated (resolved=%v gateway=%v); OpenClaw reloads it", changed, gcChanged)
			}
		}
	}
}

// waitForInitialConfig retries fetching the resolved agent config and the
// rendered gateway config until both apply. The OpenClaw gateway refuses to
// boot without gateway.mode=local, so the supervisor waits rather than start a
// gateway that can never become ready (nothing would restart it later).
// Backoff doubles up to a cap; the context bounds the wait.
func (s *Supervisor) waitForInitialConfig(ctx context.Context) error {
	backoff := 2 * time.Second
	for {
		_, pollErr := s.poll(ctx)
		if pollErr != nil {
			log.Printf("supervisor: initial config poll: %v (retrying)", pollErr)
		}
		_, gwErr := s.refreshGatewayConfig(ctx)
		if gwErr != nil {
			log.Printf("supervisor: initial gateway config fetch: %v (retrying)", gwErr)
		}
		if pollErr == nil && gwErr == nil {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(backoff):
		}
		if backoff < 30*time.Second {
			backoff *= 2
		}
	}
}

// syncCredentials writes the model credential keys (from the referenced
// Secrets) into the pod's emptyDir keys.json that the gateway's file secret
// provider reads (design §6). Content-hash guarded so a poll with no change is
// a no-op; written atomically. A nil/empty config or a missing Secret is
// skipped (the gateway's provider keeps whatever it last had).
func (s *Supervisor) syncCredentials(ctx context.Context, cfg *resolver.ResolvedAgentConfig) error {
	// A nil cfg means the poll failed or there is no instance config; keep the
	// last-good file. An empty Credentials list is authoritative: removed
	// credentials must disappear from keys.json (the gateway would otherwise
	// keep resolving a revoked key until pod recreation).
	if s.cfg.CredentialsPath == "" || cfg == nil {
		return nil
	}
	client, err := s.k8sClient()
	if err != nil {
		return fmt.Errorf("k8s client: %w", err)
	}
	ns, err := s.namespace()
	if err != nil {
		return fmt.Errorf("namespace: %w", err)
	}
	keys := map[string]string{}
	for _, cred := range cfg.Credentials {
		sec, err := client.CoreV1().Secrets(ns).Get(ctx, cred.SecretName, metav1.GetOptions{})
		if err != nil {
			// Never write a partial keys.json: dropping a failed Secret's key
			// would break a live credential. Keep the last-good file and retry
			// on the next poll.
			return fmt.Errorf("credential %q: %w", cred.SecretName, err)
		}
		if v := string(sec.Data["apiKey"]); v != "" {
			keys[cred.Env] = v
		}
	}
	data, err := json.Marshal(keys)
	if err != nil {
		return fmt.Errorf("marshal keys: %w", err)
	}
	h := fmt.Sprintf("%x", sha256.Sum256(data))
	if h == s.lastKeysHash {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(s.cfg.CredentialsPath), 0o755); err != nil {
		return err
	}
	tmp := s.cfg.CredentialsPath + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmp, s.cfg.CredentialsPath); err != nil {
		return err
	}
	s.lastKeysHash = h
	log.Printf("supervisor: credential keys synced (%d)", len(keys))
	return nil
}

// k8sClient lazily builds an in-cluster Kubernetes client (the pod's SA token)
// used to read the model credential Secrets.
func (s *Supervisor) k8sClient() (kubernetes.Interface, error) {
	if s.k8s != nil {
		return s.k8s, nil
	}
	cfg, err := rest.InClusterConfig()
	if err != nil {
		return nil, err
	}
	c, err := kubernetes.NewForConfig(cfg)
	if err != nil {
		return nil, err
	}
	s.k8s = c
	return s.k8s, nil
}

// namespace returns the pod's namespace (from the projected SA token).
func (s *Supervisor) namespace() (string, error) {
	if s.ns != "" {
		return s.ns, nil
	}
	b, err := os.ReadFile("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
	if err != nil {
		return "", err
	}
	s.ns = strings.TrimSpace(string(b))
	return s.ns, nil
}

// fetchGatewayConfig pulls the operator-rendered gateway config (openclaw.json)
// from the internal API. This is the pull-based replacement for waiting on the
// kubelet Secret-volume sync: the supervisor renders the file itself.
func (s *Supervisor) fetchGatewayConfig(ctx context.Context) ([]byte, error) {
	u := fmt.Sprintf("%s/internal/gateway/config/%s", strings.TrimRight(s.cfg.APIURL, "/"), url.PathEscape(s.cfg.User))
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("fetch %s: %w", u, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("fetch %s: %d: %s", u, resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return body, nil
}

// applyGatewayConfig writes the gateway config to ConfigPath when the bytes on disk
// differ from the desired bytes, and reports whether it wrote. Comparing against the
// file, not in-memory state, is what makes a write nobody asked for visible.
func (s *Supervisor) applyGatewayConfig(data []byte) (bool, error) {
	if s.cfg.ConfigPath == "" {
		return false, nil
	}
	current, err := readNoFollow(s.cfg.ConfigPath)
	if err != nil {
		return false, fmt.Errorf("read %s: %w", s.cfg.ConfigPath, err)
	}
	if bytes.Equal(current, data) {
		return false, nil // already the desired bytes
	}
	if err := os.MkdirAll(filepath.Dir(s.cfg.ConfigPath), 0o755); err != nil {
		return false, err
	}
	if err := writeTempAndRename(s.cfg.ConfigPath, data); err != nil {
		return false, err
	}
	log.Printf("supervisor: gateway config written (%d bytes)", len(data))
	return true, nil
}

// refreshGatewayConfig pulls the latest gateway config and applies it.
func (s *Supervisor) refreshGatewayConfig(ctx context.Context) (bool, error) {
	if s.cfg.ConfigPath == "" {
		return false, nil
	}
	data, err := s.fetchGatewayConfig(ctx)
	if err != nil {
		return false, err
	}
	return s.applyGatewayConfig(data)
}

// poll fetches the resolved config and applies it (the skills and the managed
// block of AGENTS.md, plus the revision). It reports whether the resolved config
// changed, for logging; the gateway reloads skills itself, so no restart is needed.
func (s *Supervisor) poll(ctx context.Context) (bool, error) {
	cfg, err := s.fetchConfig(ctx)
	if err != nil {
		return false, err
	}
	// Reconciled every poll, not just on a revision change: the file is the
	// agent's to edit, so drift is the normal case.
	if err := s.syncAgentsFile(cfg); err != nil {
		log.Printf("supervisor: sync AGENTS.md: %v", err)
	}
	if cfg.Empty() {
		// No instance config yet -- the gateway runs with its runtime
		// defaults; nothing else to render.
		s.lastCfg = nil
		return false, nil
	}
	s.lastCfg = cfg
	return s.applyConfig(ctx, cfg), nil
}

// applyConfig verifies the installed skills against the resolved config on every poll:
// drift does not announce itself through a revision change. A skill-sync failure is
// logged, never returned -- it must not gate the gateway start.
func (s *Supervisor) applyConfig(ctx context.Context, cfg *resolver.ResolvedAgentConfig) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	changed := s.current != cfg.Revision
	if changed {
		log.Printf("supervisor: config revision %s -> %s", revisionLabel(s.current), cfg.Revision)
		s.current = cfg.Revision
	}
	if err := s.syncSkills(ctx, cfg); err != nil {
		log.Printf("supervisor: sync skills: %v (retrying next poll)", err)
	}
	return changed
}

// revisionLabel names the revision a config sync is replacing. The first sync
// has no previous revision, and printing the empty string produced
// "config revision  -> 42c94f84db82".
func revisionLabel(from string) string {
	if from == "" {
		return "(initial)"
	}
	return from
}

// managedBlockBody composes the managed block's platform-owned text: the operating
// conventions, then the resolved instructions.
func managedBlockBody(text string) string {
	var b strings.Builder
	b.WriteString(strings.TrimSpace(personaText))
	if s := strings.TrimSpace(text); s != "" {
		b.WriteString("\n\n" + systemPromptHeader + "\n\n" + s)
	}
	return b.String()
}

// syncAgentsFile reconciles the managed block of AGENTS.md with the platform's
// desired text (persona + instructions), preserving everything outside the markers.
// A rejected block is skipped, keeping the last-good file.
func (s *Supervisor) syncAgentsFile(cfg *resolver.ResolvedAgentConfig) error {
	path := filepath.Join(s.cfg.Workspace, agentsFileName)
	text := ""
	if cfg != nil {
		text = strings.TrimSpace(cfg.Instructions)
	}
	desired := managedBlockBody(text)
	// Validate the whole block, not just the instructions: it carries the persona
	// too, and OpenClaw truncates an oversized AGENTS.md.
	if err := instructions.ValidateRendered(desired); err != nil {
		log.Printf("supervisor: %v; skipping AGENTS.md sync", err)
		return nil
	}
	current, err := readNoFollow(path)
	if err != nil {
		return err
	}
	target := reconcileManagedBlock(current, desired)
	if bytes.Equal(target, current) {
		return nil // no change (or file absent + nothing to write)
	}
	if err := writeTempAndRename(path, target); err != nil {
		return err
	}
	log.Printf("supervisor: AGENTS.md managed block synced (%d bytes)", len(target))
	return nil
}

// readNoFollow returns the file content, or nil when the file does not exist.
// AGENTS.md is agent-editable workspace content (the gateway and the supervisor
// share the pod uid), so it must not be followed through a symlink: a symlinked
// AGENTS.md could point the read (and a later rename) at an arbitrary path
// outside the workspace. A symlink is treated as absent so the next write
// replaces it with a regular file.
func readNoFollow(path string) ([]byte, error) {
	fi, err := os.Lstat(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, fmt.Errorf("stat %s: %w", path, err)
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		log.Printf("supervisor: %s is a symlink; treating as absent", path)
		return nil, nil
	}
	if !fi.Mode().IsRegular() {
		return nil, fmt.Errorf("%s is not a regular file", path)
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	return b, nil
}

// writeTempAndRename atomically replaces path with data using an exclusively
// created temporary file in the same directory (so the rename stays on one
// filesystem). os.CreateTemp uses a random suffix with O_EXCL, so a
// pre-created symlink at a predictable temp name cannot redirect the write
// outside the workspace.
func writeTempAndRename(path string, data []byte) error {
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".tmp-*")
	if err != nil {
		return fmt.Errorf("create temp in %s: %w", dir, err)
	}
	tmpName := tmp.Name()
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return fmt.Errorf("write %s: %w", tmpName, err)
	}
	if err := tmp.Close(); err != nil {
		os.Remove(tmpName)
		return fmt.Errorf("close %s: %w", tmpName, err)
	}
	if err := os.Rename(tmpName, path); err != nil {
		os.Remove(tmpName)
		return fmt.Errorf("rename %s: %w", path, err)
	}
	return nil
}

// reconcileManagedBlock returns the AGENTS.md content with the managed block set to
// `desired`, spliced between the text before and after it so agent-authored content
// survives. An empty `desired` removes the block.
func reconcileManagedBlock(current []byte, desired string) []byte {
	startIdx := bytes.Index(current, []byte(systemPromptStart))
	var prefix, suffix []byte
	if startIdx >= 0 {
		// The end marker is searched from the start marker so a stray end
		// marker earlier in the file cannot truncate user content. A missing
		// end marker means the block is unterminated (agent edit); drop
		// everything from the start marker to EOF rather than duplicate it.
		prefix = current[:startIdx]
		if rel := bytes.Index(current[startIdx:], []byte(systemPromptEnd)); rel >= 0 {
			suffix = current[startIdx+rel+len(systemPromptEnd):]
		}
	} else {
		prefix = current
	}

	block := ""
	if strings.TrimSpace(desired) != "" {
		block = systemPromptStart + "\n" +
			strings.TrimSpace(desired) + "\n" + systemPromptEnd
	}
	return spliceSections(prefix, block, suffix)
}

// spliceSections joins up to three text sections with a blank line between each
// pair, so the managed block is a self-contained section regardless of what the
// agent wrote before or after it. Leading/trailing blank lines of each section
// are trimmed; the result is nil when every section is blank.
func spliceSections(prefix []byte, block string, suffix []byte) []byte {
	var out []byte
	flush := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		if len(out) > 0 {
			out = append(out, '\n', '\n')
		}
		out = append(out, s...)
	}
	flush(string(prefix))
	flush(block)
	flush(string(suffix))
	if len(out) == 0 {
		return nil
	}
	return append(out, '\n')
}

// fetchConfig pulls the resolved agent config from the internal API.
func (s *Supervisor) fetchConfig(ctx context.Context) (*resolver.ResolvedAgentConfig, error) {
	u := fmt.Sprintf("%s/internal/agents/%s/config", strings.TrimRight(s.cfg.APIURL, "/"), url.PathEscape(s.cfg.User))
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("fetch %s: %w", u, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("fetch %s: %d: %s", u, resp.StatusCode, strings.TrimSpace(string(body)))
	}
	// The payload is enveloped under "config" (the documented shape of this
	// endpoint). Decoding it blindly would turn a payload in any other shape --
	// a bare config, a renamed key -- into a zero value, and a zero config
	// silently skips the device pairing that gates the approval channel: the
	// failure then surfaces much later as an unrelated-looking NOT_PAIRED on the
	// first gated chat turn.
	//
	// A present-but-null "config" is a different thing from a missing one, and
	// must keep working: the endpoint answers null for a user whose instance has
	// no resolved config yet, and poll() has a branch for exactly that state.
	// Only the missing key is a contract mismatch, and that one fails loudly.
	var envelope map[string]json.RawMessage
	if err := json.Unmarshal(body, &envelope); err != nil {
		return nil, fmt.Errorf("decode config: %w", err)
	}
	raw, ok := envelope["config"]
	if !ok {
		return nil, fmt.Errorf("decode config: response carries no \"config\" field (contract mismatch?)")
	}
	var cfg resolver.ResolvedAgentConfig
	if string(raw) != "null" {
		if err := json.Unmarshal(raw, &cfg); err != nil {
			return nil, fmt.Errorf("decode config: %w", err)
		}
	}
	return &cfg, nil
}

// syncSkills installs the resolved skills under Workspace/skills/<name>/, verifies
// them on every call, and removes the rendered directories no longer in the set.
func (s *Supervisor) syncSkills(ctx context.Context, cfg *resolver.ResolvedAgentConfig) error {
	skillsDir := filepath.Join(s.cfg.Workspace, "skills")
	if err := os.MkdirAll(skillsDir, 0o755); err != nil {
		return err
	}
	wanted := make(map[string]*resolver.ResolvedSkill, len(cfg.Skills))
	for i := range cfg.Skills {
		wanted[cfg.Skills[i].Name] = &cfg.Skills[i]
	}
	entries, err := os.ReadDir(skillsDir)
	if err != nil {
		return err
	}
	for _, e := range entries {
		if _, ok := wanted[e.Name()]; ok {
			continue
		}
		// Only a directory carrying our marker is ours to remove; anything else is
		// the agent's own skill and stays.
		if !markerPresent(filepath.Join(skillsDir, e.Name())) {
			continue
		}
		if err := os.RemoveAll(filepath.Join(skillsDir, e.Name())); err != nil {
			return err
		}
	}
	for name, skill := range wanted {
		if err := s.syncSkill(ctx, *skill, skillsDir); err != nil {
			return fmt.Errorf("sync skill %s: %w", name, err)
		}
	}
	return nil
}

// fetchSkillTar pulls a skill's tar from the internal API.
func (s *Supervisor) fetchSkillTar(ctx context.Context, name string) ([]byte, error) {
	u := fmt.Sprintf("%s/internal/skills/%s/tar", strings.TrimRight(s.cfg.APIURL, "/"), url.PathEscape(name))
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	resp, err := s.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("fetch %s: %d", u, resp.StatusCode)
	}
	return io.ReadAll(resp.Body)
}

// syncSkill installs one skill and re-verifies it on every later poll against the
// tree hash this process derived from the platform's tarball. A skill with no stored
// expectation is fetched, so verification always starts from platform content.
func (s *Supervisor) syncSkill(ctx context.Context, rs resolver.ResolvedSkill, skillsDir string) error {
	dir := filepath.Join(skillsDir, rs.Name)
	identity := skillIdentity(rs)
	if want, ok := s.expectations[rs.Name]; ok && want.identity == identity {
		got, err := skill.TreeHash(dir, skillMarker)
		switch {
		case err != nil:
			// Unreadable -- most often the directory is gone -- is drift too: reinstall.
			log.Printf("supervisor: skill %s unreadable (%v); reinstalling", rs.Name, err)
		case got != want.tree:
			log.Printf("supervisor: skill %s content drifted; reinstalling", rs.Name)
		case !markerPresent(dir):
			// Absence is drift even though the tree hash skips the marker.
			log.Printf("supervisor: skill %s lost its ownership marker; reinstalling", rs.Name)
		default:
			return nil // verified -- no fetch
		}
	}
	tarBytes, err := s.fetchSkillTar(ctx, rs.Name)
	if err != nil {
		return err
	}
	if rs.Sha256 != "" {
		h := sha256.Sum256(tarBytes)
		if got := hex.EncodeToString(h[:]); got != rs.Sha256 {
			return fmt.Errorf("skill %s: sha256 mismatch (%s != %s)", rs.Name, got, rs.Sha256)
		}
	}
	// Stage into a temp dir first; the installed dir stays untouched.
	tmpDir, err := os.MkdirTemp(skillsDir, "."+rs.Name+".tmp-*")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmpDir)
	if err := skill.ExtractTar(bytes.NewReader(tarBytes), tmpDir); err != nil {
		return err
	}
	// Hash the staged content first: TreeHash skips the marker, so the directory
	// still hashes to `tree` once the marker below lands in it.
	tree, err := skill.TreeHash(tmpDir, skillMarker)
	if err != nil {
		return err
	}
	body, err := json.Marshal(skillMarkerFile{Skill: rs.Name, Revision: rs.Revision, Tree: tree})
	if err != nil {
		return err
	}
	// Written into the staged dir, so a marker failure aborts before the swap.
	if err := os.WriteFile(filepath.Join(tmpDir, skillMarker), body, 0o644); err != nil {
		return err
	}
	// Swap: move the current dir aside, bring the staged dir in, drop the backup
	// only after the swap succeeds.
	backup := dir + ".backup"
	// A leftover backup would make the rename below fail on every later poll, so
	// clear it before it can wedge this skill forever.
	_ = os.RemoveAll(backup)
	if _, err := os.Lstat(dir); err == nil {
		if err := os.Rename(dir, backup); err != nil {
			return err
		}
	}
	if err := os.Rename(tmpDir, dir); err != nil {
		_ = os.Rename(backup, dir) // best-effort restore
		return err
	}
	if err := os.RemoveAll(backup); err != nil {
		return err
	}
	s.expectations[rs.Name] = skillExpectation{identity: identity, tree: tree}
	log.Printf("supervisor: skill %s/%s installed (tree %.12s)", rs.Name, rs.Revision, tree)
	return nil
}

// ensureGateway runs at boot and on each poll. Node reads NODE_EXTRA_CA_CERTS
// once per process, so a new bundle needs a fresh child. Reopen the projected
// file each time to follow kubelet's symlink swaps. Keep a healthy child on
// transient read errors or an empty/malformed replacement.
func (s *Supervisor) ensureGateway(ctx context.Context) error {
	var digest [sha256.Size]byte
	if path := s.cfg.ExtraCACertsPath; path != "" {
		data, err := os.ReadFile(path)
		if err != nil {
			return fmt.Errorf("read platform CA: %w", err)
		}
		digest = sha256.Sum256(data)
		if digest != s.caDigest && !x509.NewCertPool().AppendCertsFromPEM(data) {
			return errors.New("platform CA bundle contains no valid certificates")
		}
	}
	if s.cmd != nil {
		if digest == s.caDigest {
			return nil
		}
		log.Print("supervisor: platform CA changed, restarting gateway")
		s.stopGateway()
	}
	if err := s.startGateway(ctx); err != nil {
		return err
	}
	s.devicePaired = false // Recheck persisted pairing against the new gateway.
	s.caDigest = digest
	return nil
}

// startGateway launches the OpenClaw gateway as a child process.
func (s *Supervisor) startGateway(ctx context.Context) error {
	s.cmdMu.Lock()
	defer s.cmdMu.Unlock()
	if len(s.cfg.GatewayCmd) == 0 {
		return fmt.Errorf("no gateway command configured")
	}
	cmd := exec.CommandContext(ctx, s.cfg.GatewayCmd[0], s.cfg.GatewayCmd[1:]...)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		// Leave no stale child: a nil cmd lets the tick's crash recovery retry,
		// and stopGateway returns immediately instead of waiting on a channel
		// that (with no child) would never signal.
		s.cmd = nil
		return err
	}
	s.cmd = cmd
	// Reap the child and signal its exit so Run can respawn it on crash.
	waitCh := make(chan error, 1)
	s.waitCh = waitCh
	go func() {
		waitCh <- cmd.Wait()
	}()
	log.Printf("supervisor: gateway started (pid %d)", cmd.Process.Pid)
	return nil
}

// stopGateway terminates the gateway process if running.
func (s *Supervisor) stopGateway() {
	s.cmdMu.Lock()
	defer s.cmdMu.Unlock()
	if s.cmd == nil || s.cmd.Process == nil {
		return
	}
	// Wait owns ProcessState. Its channel is buffered even if the child
	// already exited; Run clears cmd when it consumes the exit notification.
	_ = s.cmd.Process.Signal(syscall.SIGTERM)
	if s.waitCh != nil {
		var err error
		select {
		case err = <-s.waitCh:
		case <-time.After(30 * time.Second):
			_ = s.cmd.Process.Kill()
			err = <-s.waitCh
		}
		// A signal exit is expected when stopping a healthy child.
		var exit *exec.ExitError
		if err != nil && (!errors.As(err, &exit) || exit.ExitCode() != -1) {
			log.Printf("supervisor: gateway shutdown: %v", err)
		}
	}
	s.cmd = nil
}
