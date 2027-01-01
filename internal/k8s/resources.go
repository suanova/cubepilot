package k8s

import (
	"fmt"
	"strconv"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
)

func int64Ptr(v int64) *int64 { return &v }
func boolPtr(v bool) *bool    { return &v }

// PlatformCAVolume identifies the agent's optional public certificate mount.
const PlatformCAVolume = "platform-ca"

// NodeExtraCACertsEnv names the startup-only Node.js trust bundle setting.
const NodeExtraCACertsEnv = "NODE_EXTRA_CA_CERTS"

// AgentSpec carries the inputs shared by the per-user agent resources. The
// user identity is passed per call (each resource builder takes a user).
type AgentSpec struct {
	Namespace string
	Image     string
	// PullPolicy is the image pull policy for the instance Pod's containers,
	// configured once for the whole deployment (chart value imagePullPolicy ->
	// CUBEPILOT_AGENT_IMAGE_PULL_POLICY). It is always set explicitly: left
	// empty, the kubelet derives it from the tag, and the default :latest agent
	// tag would make every Pod pull from the registry -- ignoring an image that
	// kind just side-loaded (issue #198).
	PullPolicy   corev1.PullPolicy
	GatewayToken string
	Port         int32
	// AgentUser is the instance owner (the supervisor's CUBEPILOT_AGENT_USER
	// -- it pulls the resolved config for exactly this user).
	AgentUser string
	// UserKubeconfigSecret is the per-user kubeconfig Secret (key "config")
	// mounted as the pod's default ~/.kube/config, so kubectl runs as the user
	// (design §5.3). Required -- the shared agent-kubeconfig is only ever the
	// secondary discovery mount, never the default (issue #100 removed the
	// placeholder-identity fallback).
	UserKubeconfigSecret string
	// PlatformCAConfigMap names the optional CA bundle in the Pod namespace.
	PlatformCAConfigMap string
	// LogLevel is the supervisor's CUBEPILOT_LOG_LEVEL inside the Pod. It
	// comes from the operator's AgentLogLevel, not its own LogLevel.
	LogLevel int
	// DataStorageClassName pins the per-user data PVC to a StorageClass. Empty
	// follows the cluster default.
	DataStorageClassName string
	// NodeSelector and Tolerations place the per-user Pods. Empty follows the
	// cluster scheduler; the chart passes them through, since it renders no
	// agent workload itself.
	NodeSelector map[string]string
	Tolerations  []corev1.Toleration
}

func (s AgentSpec) pvcName(user string) string { return ResourceName("data", user) }
func (s AgentSpec) svcName(user string) string { return ResourceName("agent", user) }
func (s AgentSpec) podName(user string) string { return ResourceName("agent", user) }

// DataPVC returns the per-user PVC that persists sessions/memory (FR-M2-004).
func (s AgentSpec) DataPVC(user string) *corev1.PersistentVolumeClaim {
	return s.DataPVCFor(s.pvcName(user), user, "1Gi")
}

// DataPVCFor builds a per-instance data PVC (design §3.2: one PVC per
// instance, source of truth = instance data directory; default 1Gi).
// Name/labels follow the instance identity.
func (s AgentSpec) DataPVCFor(name, instance string, size string) *corev1.PersistentVolumeClaim {
	if size == "" {
		size = "1Gi"
	}
	labels := map[string]string{AgentLabelApp: "true"}
	if instance != "" {
		labels[AgentLabelUser] = instance
	}
	return &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: s.Namespace,
			Labels:    labels,
		},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes:      []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			StorageClassName: strPtrOrNil(s.DataStorageClassName),
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{
					corev1.ResourceStorage: resource.MustParse(size),
				},
			},
		},
	}
}

// strPtrOrNil returns nil for an empty string so the PVC follows the cluster
// default StorageClass instead of requesting one named "".
func strPtrOrNil(v string) *string {
	if v == "" {
		return nil
	}
	return &v
}

// Service returns the ClusterIP service exposing the agent gateway on s.Port.
func (s AgentSpec) Service(user string) *corev1.Service {
	return s.ServiceFor(s.svcName(user), user, s.podName(user))
}

// ServiceFor builds the ClusterIP service exposing an agent instance gateway.
// The selector must match the Pod labels (AgentLabelApp + AgentLabelUser =
// instance) so the service actually routes to the instance Pod.
func (s AgentSpec) ServiceFor(name, instance, _ string) *corev1.Service {
	labels := map[string]string{AgentLabelApp: "true"}
	if instance != "" {
		labels[AgentLabelUser] = instance
	}
	selector := map[string]string{AgentLabelApp: "true"}
	if instance != "" {
		selector[AgentLabelUser] = instance
	}
	return &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: s.Namespace,
			Labels:    labels,
		},
		Spec: corev1.ServiceSpec{
			Selector: selector,
			Ports: []corev1.ServicePort{{
				Name:       "gateway",
				Port:       s.Port,
				TargetPort: intstr.FromInt(int(s.Port)),
			}},
		},
	}
}

// Pod returns the per-user OpenClaw gateway Pod. Config is injected from the
// shared openclaw-config Secret (subPath over the PVC); kubeconfig from the
// per-user Secret (default, user operations) + the platform agent-kubeconfig
// (discovery) -- see AgentSpec.UserKubeconfigSecret; mutable state lives in the
// per-user PVC.
func (s AgentSpec) Pod(user string) *corev1.Pod {
	return s.PodFor(s.podName(user), user, s.pvcName(user), s.svcName(user))
}

// PodFor builds the per-user OpenClaw gateway Pod for an agent instance.
// Config is injected from the shared openclaw-config Secret (subPath over the
// PVC). Kubeconfig is dual (design §5.3 / issue #19): the user's own
// (UserKubeconfigSecret, default ~/.kube/config) for user operations, plus the
// shared platform agent-kubeconfig on a secondary path for schema discovery.
// Mutable state lives in the per-instance data PVC (design §3.4: the platform
// holds zero agent-private data).
func (s AgentSpec) PodFor(name, instance, pvcName, svcName string) *corev1.Pod {
	port := s.Port
	labels := map[string]string{AgentLabelApp: "true"}
	if instance != "" {
		labels[AgentLabelUser] = instance
	}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: s.Namespace,
			Labels:    labels,
		},
		Spec: corev1.PodSpec{
			ServiceAccountName: ServiceAccountName,
			NodeSelector:       s.NodeSelector,
			Tolerations:        s.Tolerations,
			// Instance minimum privilege (design §6): non-root, seccomp
			// RuntimeDefault, drop ALL capabilities. The image runs as the
			// `node` user (uid/gid 1000); FSGroup makes the mounted PVC
			// group-writable so it can persist sessions (FR-M2-004).
			SecurityContext: &corev1.PodSecurityContext{
				FSGroup:            int64Ptr(1000),
				RunAsNonRoot:       boolPtr(true),
				SeccompProfile:     &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
				SupplementalGroups: []int64{1000},
			},
			InitContainers: []corev1.Container{
				// Seed the workspace from the image's read-only layer into the
				// per-instance PVC (design §3.6: runtime caches live on the
				// instance PVC, not the image). The copy is no-clobber, so a file
				// the agent has since written is left alone.
				{
					Name:            "seed-workspace",
					Image:           s.Image,
					ImagePullPolicy: s.PullPolicy,
					Command:         []string{"sh", "-c", "mkdir -p /mnt/data/workspace && cp -a -n /opt/cubepilot/workspace/. /mnt/data/workspace/ 2>/dev/null || true"},
					VolumeMounts: []corev1.VolumeMount{
						{Name: "data", MountPath: "/mnt/data"},
					},
					SecurityContext: &corev1.SecurityContext{
						RunAsNonRoot:             boolPtr(true),
						RunAsUser:                int64Ptr(1000),
						RunAsGroup:               int64Ptr(1000),
						ReadOnlyRootFilesystem:   boolPtr(true),
						AllowPrivilegeEscalation: boolPtr(false),
						Capabilities: &corev1.Capabilities{
							Drop: []corev1.Capability{"ALL"},
						},
					},
					Resources: corev1.ResourceRequirements{
						Requests: corev1.ResourceList{
							corev1.ResourceCPU:    resource.MustParse("100m"),
							corev1.ResourceMemory: resource.MustParse("512Mi"),
						},
						Limits: corev1.ResourceList{
							corev1.ResourceCPU:    resource.MustParse("1"),
							corev1.ResourceMemory: resource.MustParse("2Gi"),
						},
					},
				},
			},
			Containers: []corev1.Container{{
				// The supervisor is pid 1: it pulls the resolved agent config (internal API) and runs
				// the OpenClaw gateway as a child. The gateway reloads its own config, so a config
				// change needs no restart. A CA rotation respawns just the child.
				Name:            "supervisor",
				Image:           s.Image,
				ImagePullPolicy: s.PullPolicy,
				Command:         []string{"cubepilot-supervisor"},
				// The supervisor needs a writable scratch dir (node caches, temp
				// files) but the rest of the filesystem is read-only. RunAsUser
				// is explicit because the image declares a non-numeric user
				// (node) -- kubelet cannot verify non-root from a name alone.
				SecurityContext: &corev1.SecurityContext{
					RunAsNonRoot:             boolPtr(true),
					RunAsUser:                int64Ptr(1000),
					RunAsGroup:               int64Ptr(1000),
					ReadOnlyRootFilesystem:   boolPtr(true),
					AllowPrivilegeEscalation: boolPtr(false),
					Capabilities: &corev1.Capabilities{
						Drop: []corev1.Capability{"ALL"},
					},
				},
				Resources: corev1.ResourceRequirements{
					Requests: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse("100m"),
						corev1.ResourceMemory: resource.MustParse("512Mi"),
					},
					Limits: corev1.ResourceList{
						corev1.ResourceCPU:    resource.MustParse("1"),
						corev1.ResourceMemory: resource.MustParse("2Gi"),
					},
				},
				Env: []corev1.EnvVar{
					{Name: "HOME", Value: "/home/node"},
					{Name: "OPENCLAW_HOME", Value: "/home/node"},
					{Name: "OPENCLAW_STATE_DIR", Value: "/home/node/.openclaw"},
					// The gateway reads openclaw.json from its default path
					// (~/.openclaw/openclaw.json); the supervisor renders it by pulling
					// the operator's config from the internal API.
					{Name: "OPENCLAW_ALLOW_OLDER_BINARY_DESTRUCTIVE_ACTIONS", Value: "1"},
					// Supervisor wiring: which user's resolved config to pull.
					{Name: "CUBEPILOT_AGENT_USER", Value: s.AgentUser},
					{Name: "CUBEPILOT_WORKSPACE", Value: "/home/node/.openclaw/workspace"},
					// The supervisor's own verbosity. Set from the operator's
					// CUBEPILOT_AGENT_LOG_LEVEL so it stays independent of the
					// operator's level.
					{Name: "CUBEPILOT_LOG_LEVEL", Value: strconv.Itoa(s.LogLevel)},
					// The supervisor pulls its config from the platform API in its
					// OWN namespace (issue #172). The chart installs into any
					// namespace, so the URL is derived from the Pod's namespace via
					// the downward API instead of a hardcoded one. POD_NAMESPACE
					// MUST be declared BEFORE the URL that references it: the
					// kubelet only expands $(VAR) for env vars defined earlier in
					// this list.
					{
						Name:      PodNamespaceEnv,
						ValueFrom: &corev1.EnvVarSource{FieldRef: &corev1.ObjectFieldSelector{FieldPath: "metadata.namespace"}},
					},
					{Name: APIURLEnv, Value: fmt.Sprintf("http://%s.$(%s).svc:%d", APIServiceName, PodNamespaceEnv, APIServicePort)},
					// Dual-kubeconfig paths (issue #19): user (default, ops) and
					// platform (discovery). The discovery skill references the
					// platform path via --kubeconfig=$CUBEPILOT_PLATFORM_KUBECONFIG.
					{Name: UserKubeconfigEnv, Value: UserKubeconfigPath},
					{Name: PlatformKubeconfigEnv, Value: PlatformKubeconfigPath},
					{
						Name: "OPENCLAW_GATEWAY_TOKEN",
						ValueFrom: &corev1.EnvVarSource{
							SecretKeyRef: &corev1.SecretKeySelector{
								LocalObjectReference: corev1.LocalObjectReference{Name: ConfigSecretName},
								Key:                  "gatewayToken",
							},
						},
					},
				},
				Ports: []corev1.ContainerPort{{ContainerPort: port}},
				VolumeMounts: []corev1.VolumeMount{
					// The workspace is the default ~/.openclaw/workspace (= PVC
					// root / workspace subdir); no explicit mount or env needed.
					{Name: "data", MountPath: "/home/node/.openclaw"},
					{Name: "kubeconfig", MountPath: UserKubeconfigPath, SubPath: "config"},
					{Name: "platform-kubeconfig", MountPath: PlatformKubeconfigPath, SubPath: "config"},
					{Name: "scratch", MountPath: "/tmp"},
					// OpenClaw's gateway keeps its SQLite worker cache under
					// ~/.cache (since 2026.8.1 it hard-fails when this dir is
					// unwritable) -- the emptyDir keeps it writable alongside the
					// read-only root filesystem.
					{Name: "cache", MountPath: "/home/node/.cache"},
					// The supervisor writes the model credential keys here
					// (keys.json); the gateway's file secret provider reads them.
					// EmptyDir (memory) so keys never persist on the PVC.
					{Name: "cubepilot-keys", MountPath: CredentialsDir},
				},
				ReadinessProbe: &corev1.Probe{
					ProbeHandler: corev1.ProbeHandler{
						HTTPGet: &corev1.HTTPGetAction{Path: "/healthz", Port: intstr.FromInt(int(port))},
					},
					InitialDelaySeconds: 5,
					PeriodSeconds:       5,
				},
			}},
			Volumes: []corev1.Volume{
				{
					Name: "data",
					VolumeSource: corev1.VolumeSource{
						PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvcName},
					},
				},
				{
					Name: "kubeconfig",
					VolumeSource: corev1.VolumeSource{
						Secret: &corev1.SecretVolumeSource{SecretName: s.UserKubeconfigSecret},
					},
				},
				{
					// Platform read-only / discovery kubeconfig (cubepilot-agent
					// SA). Mounted separately so only schema discovery uses it
					// via --kubeconfig=$CUBEPILOT_PLATFORM_KUBECONFIG.
					Name: "platform-kubeconfig",
					VolumeSource: corev1.VolumeSource{
						Secret: &corev1.SecretVolumeSource{SecretName: KubeconfigSecretName},
					},
				},
				{
					Name: "scratch",
					VolumeSource: corev1.VolumeSource{
						EmptyDir: &corev1.EmptyDirVolumeSource{},
					},
				},
				{
					// Gateway cache dir (see the supervisor container mount).
					Name: "cache",
					VolumeSource: corev1.VolumeSource{
						EmptyDir: &corev1.EmptyDirVolumeSource{},
					},
				},
				{
					// Credential keys for the gateway's file secret provider;
					// memory-backed so keys never touch node disk or the PVC.
					Name: "cubepilot-keys",
					VolumeSource: corev1.VolumeSource{
						EmptyDir: &corev1.EmptyDirVolumeSource{Medium: corev1.StorageMediumMemory},
					},
				},
			},
		},
	}
	if s.PlatformCAConfigMap != "" {
		// A directory mount follows kubelet's atomic ConfigMap updates. A
		// subPath mount would keep the old CA until the Pod was replaced.
		const dir = "/etc/cubestack-ca"
		pod.Spec.Volumes = append(pod.Spec.Volumes, corev1.Volume{
			Name: PlatformCAVolume,
			VolumeSource: corev1.VolumeSource{ConfigMap: &corev1.ConfigMapVolumeSource{
				LocalObjectReference: corev1.LocalObjectReference{Name: s.PlatformCAConfigMap},
				Items:                []corev1.KeyToPath{{Key: "ca.crt", Path: "ca.crt"}},
			}},
		})
		supervisor := &pod.Spec.Containers[0]
		supervisor.VolumeMounts = append(supervisor.VolumeMounts, corev1.VolumeMount{
			Name: PlatformCAVolume, MountPath: dir, ReadOnly: true,
		})
		supervisor.Env = append(supervisor.Env, corev1.EnvVar{Name: NodeExtraCACertsEnv, Value: dir + "/ca.crt"})
	}
	return pod
}
