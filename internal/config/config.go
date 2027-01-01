// Package config loads CubePilot configuration from environment variables.
package config

import (
	"encoding/json"
	"os"
	"strconv"
	"time"

	corev1 "k8s.io/api/core/v1"
)

// DefaultLLMEndpoint is the default OpenAI-compatible base URL of the platform
// default LLM (the builtin cubepilot model).
const DefaultLLMEndpoint = "https://api.deepseek.com"

// DefaultLLMModel is the default model name (backend model id) of the platform
// default LLM (the builtin cubepilot model).
const DefaultLLMModel = "deepseek-v4-flash"

// Config holds all runtime configuration for the assistant service + instance manager.
type Config struct {
	// Listen is the HTTP listen address for the assistant service (Portal + API).
	Listen string

	// Namespace is the Kubernetes namespace where per-user agent Pods live.
	Namespace string

	// AgentImage is the per-user OpenClaw agent image (with kubectl + skill catalog).
	AgentImage string

	// AgentImagePullPolicy is the image pull policy for the per-user agent Pods
	// (one value for the whole deployment, alongside AgentImage). IfNotPresent
	// is the default so a locally built image that was loaded into the cluster
	// is used as-is; production installs that track rolling :latest builds set
	// CUBEPILOT_AGENT_IMAGE_PULL_POLICY=Always.
	AgentImagePullPolicy string

	// AgentDataStorageClass pins the per-user data PVC; empty follows the
	// cluster default (kind/local-path in tests). Production sets
	// ceph-rbd-ephemeral: the workspace must stay a block volume.
	AgentDataStorageClass string

	// AgentNodeSelector and AgentTolerations schedule the per-user agent Pods.
	// They arrive as JSON from the chart's agents.nodeSelector /
	// agents.tolerations values -- the chart renders no agent workload, so this
	// is the only way to place the Pods the operator creates at runtime.
	AgentNodeSelector map[string]string
	AgentTolerations  []corev1.Toleration

	// PlatformCAConfigMap supplies the optional ca.crt trust bundle mounted
	// into agent Pods. PlatformGatewayURL migrates the cubestack provider
	// in the built-in template when the platform switches TLS on or off.
	PlatformCAConfigMap string
	PlatformGatewayURL  string

	// GatewayToken is the bearer token used to authenticate against each agent
	// gateway (mirrors gateway.auth.token in the injected openclaw.json).
	GatewayToken string

	// LLMEndpoint is the OpenAI-compatible base URL of the platform default LLM
	// (the builtin AgentTemplate's model endpoint). Empty by default: no default
	// model is seeded until an endpoint AND model are configured. The apiKey
	// lives in the cubepilot-llm Secret, never here.
	LLMEndpoint string

	// LLMModel is the model name (backend model id) of the platform default LLM
	// (the builtin AgentTemplate's model name). Empty by default; must match the
	// configured LLM endpoint's allow-list when set.
	LLMModel string

	// Replicas is the desired Instance Manager / scheduler replica count used
	// for leader election. 1 = no election (single replica).
	Replicas int

	// GCWindow is the retention window for per-user data directories
	// (design doc §5.1: 48~72h sliding window). Session/transcript files older
	// than this are pruned by the manager's GC pass.
	GCWindow time.Duration

	// GCWatermark is the PVC usage ratio that triggers an aggressive GC + log
	// warning (design doc §10: watermark >70% triggers cleanup/alert).
	GCWatermark float64

	// DefaultUser is used when a request carries no explicit operator identity.
	DefaultUser string

	// AgentPort is the port the OpenClaw gateway listens on inside each agent Pod.
	AgentPort int

	// DataDir is where platform metadata (tasks / reports / audit / agent config)
	// is persisted as JSON files -- backed by a PVC on the backend Pod.
	DataDir string

	// MetricsAddr is the bind address for the operator's controller-runtime
	// metrics endpoint ("0" disables).
	MetricsAddr string

	// ProbeAddr is the bind address for the operator's health/ready probes
	// ("0" disables).
	ProbeAddr string

	// LogLevel is the verbosity handed to controller-runtime and client-go.
	// 0 emits V(0) and every error; each increment admits one more V level.
	// Level 8 is client-go's request/response body dump, which prints whole
	// objects -- Secret bodies included.
	LogLevel int

	// AgentLogLevel is the level the operator passes to the per-user agent
	// Pods for their supervisor. Separate from LogLevel because the
	// supervisor's client-go calls read Secrets: raising the operator's level
	// to debug it must not raise theirs.
	AgentLogLevel int

	// SkillsDir is the skill repository root (shared volume). Owned by the API
	// server (publish + seed + serve); agent Pods never mount it (the
	// supervisor pulls over HTTP).
	SkillsDir string
}

// Load reads configuration from the environment, applying defaults.
func Load() Config {
	cfg := Config{
		Listen:     getenv("CUBEPILOT_LISTEN", ":8080"),
		Namespace:  getenv("CUBEPILOT_NAMESPACE", "cubepilot"),
		AgentImage: getenv("CUBEPILOT_AGENT_IMAGE", "harbor.isuanova.com/suanova/cubepilot-openclaw:local"),
		// IfNotPresent by default: the agent image tag is :latest on a chart
		// install, and Kubernetes would otherwise default an unset policy to
		// Always -- pulling over an image that kind just side-loaded.
		AgentImagePullPolicy:  getenv("CUBEPILOT_AGENT_IMAGE_PULL_POLICY", "IfNotPresent"),
		AgentDataStorageClass: getenv("CUBEPILOT_AGENT_DATA_STORAGE_CLASS", ""),
		AgentNodeSelector:     getStringMap("CUBEPILOT_AGENT_NODE_SELECTOR"),
		AgentTolerations:      getTolerations("CUBEPILOT_AGENT_TOLERATIONS"),
		PlatformCAConfigMap:   os.Getenv("CUBEPILOT_PLATFORM_CA_CONFIG_MAP"),
		PlatformGatewayURL:    os.Getenv("CUBEPILOT_PLATFORM_GATEWAY_URL"),
		GatewayToken:          os.Getenv("CUBEPILOT_GATEWAY_TOKEN"),
		// Empty by default: no platform default model is seeded unless an
		// endpoint + model are configured (the builtin template is then created
		// model-less and LLMs are added from the Portal).
		LLMEndpoint:   getenv("CUBEPILOT_LLM_ENDPOINT", ""),
		LLMModel:      getenv("CUBEPILOT_LLM_MODEL", ""),
		Replicas:      getInt("CUBEPILOT_REPLICAS", 1),
		GCWindow:      getDuration("CUBEPILOT_GC_WINDOW", 72*time.Hour),
		GCWatermark:   getFloat("CUBEPILOT_GC_WATERMARK", 0.7),
		DefaultUser:   getenv("CUBEPILOT_DEFAULT_USER", "admin"),
		AgentPort:     getInt("CUBEPILOT_AGENT_PORT", 18789),
		DataDir:       getenv("CUBEPILOT_DATA_DIR", "/opt/cubepilot/data"),
		MetricsAddr:   getenv("CUBEPILOT_METRICS_ADDR", "0"),
		ProbeAddr:     getenv("CUBEPILOT_PROBE_ADDR", "0"),
		SkillsDir:     getenv("CUBEPILOT_SKILLS_DIR", "/var/lib/cubepilot/skills"),
		LogLevel:      getInt("CUBEPILOT_LOG_LEVEL", 0),
		AgentLogLevel: getInt("CUBEPILOT_AGENT_LOG_LEVEL", 0),
	}
	return cfg
}

func getenv(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func getDuration(key string, def time.Duration) time.Duration {
	v := os.Getenv(key)
	if v == "" {
		return def
	}
	d, err := time.ParseDuration(v)
	if err != nil {
		return def
	}
	return d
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

func getFloat(key string, def float64) float64 {
	v := os.Getenv(key)
	if v == "" {
		return def
	}
	n, err := strconv.ParseFloat(v, 64)
	if err != nil {
		return def
	}
	return n
}

// getStringMap parses a JSON-encoded map env var. Invalid JSON is ignored, as
// with the numeric helpers: a bad value must not keep the operator from
// starting, and the Pod keeps the chart's default scheduling.
func getStringMap(key string) map[string]string {
	v := os.Getenv(key)
	if v == "" {
		return nil
	}
	m := map[string]string{}
	if err := json.Unmarshal([]byte(v), &m); err != nil {
		return nil
	}
	return m
}

// getTolerations parses a JSON-encoded tolerations list env var.
func getTolerations(key string) []corev1.Toleration {
	v := os.Getenv(key)
	if v == "" {
		return nil
	}
	var t []corev1.Toleration
	if err := json.Unmarshal([]byte(v), &t); err != nil {
		return nil
	}
	return t
}
