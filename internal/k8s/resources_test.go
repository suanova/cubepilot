package k8s

import (
	"strconv"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
)

// testAgentSpec returns the shared AgentSpec the resource builders are tested
// with.
func testAgentSpec() AgentSpec {
	return AgentSpec{
		Namespace:            "cubepilot",
		Image:                "registry.example/cubepilot-agent:test",
		GatewayToken:         "test-token",
		Port:                 8080,
		AgentUser:            "alice",
		UserKubeconfigSecret: UserKubeconfigSecretFor("alice"),
	}
}

// TestDataPVCStorageClass pins the per-instance claim: empty follows the
// cluster default, a configured class is written through, and the access mode
// stays ReadWriteOnce (one Pod per instance, with a live SQLite database).
func TestDataPVCStorageClass(t *testing.T) {
	spec := testAgentSpec()
	pvc := spec.DataPVCFor("data-alice", "alice", "")
	if pvc.Spec.StorageClassName != nil {
		t.Errorf("storageClassName = %q, want nil (cluster default)", *pvc.Spec.StorageClassName)
	}

	spec.DataStorageClassName = "ceph-rbd-ephemeral"
	pvc = spec.DataPVCFor("data-alice", "alice", "")
	if pvc.Spec.StorageClassName == nil || *pvc.Spec.StorageClassName != "ceph-rbd-ephemeral" {
		t.Errorf("storageClassName = %v, want ceph-rbd-ephemeral", pvc.Spec.StorageClassName)
	}
	if got := pvc.Spec.AccessModes; len(got) != 1 || got[0] != corev1.ReadWriteOnce {
		t.Errorf("accessModes = %v, want [ReadWriteOnce]", got)
	}
}

// TestAgentPodScheduling verifies the deployment-wide nodeSelector/tolerations
// reach the Pod the operator creates -- the chart renders no agent workload, so
// it cannot schedule them itself.
func TestAgentPodScheduling(t *testing.T) {
	spec := testAgentSpec()
	spec.NodeSelector = map[string]string{"node-role.kubernetes.io/control-plane": ""}
	spec.Tolerations = []corev1.Toleration{{
		Key:      "node-role.kubernetes.io/control-plane",
		Operator: corev1.TolerationOpExists,
		Effect:   corev1.TaintEffectNoSchedule,
	}}
	pod := spec.Pod("alice")
	if got, ok := pod.Spec.NodeSelector["node-role.kubernetes.io/control-plane"]; !ok || got != "" {
		t.Errorf("nodeSelector = %v, want the control-plane selector", pod.Spec.NodeSelector)
	}
	if len(pod.Spec.Tolerations) != 1 ||
		pod.Spec.Tolerations[0].Key != "node-role.kubernetes.io/control-plane" ||
		pod.Spec.Tolerations[0].Effect != corev1.TaintEffectNoSchedule {
		t.Errorf("tolerations = %v, want the control-plane NoSchedule toleration", pod.Spec.Tolerations)
	}
}

// TestAgentPodSchedulingDefault verifies an unconfigured spec leaves the Pod
// on the cluster scheduler (empty is not the same as a zero-value selector).
func TestAgentPodSchedulingDefault(t *testing.T) {
	pod := testAgentSpec().Pod("alice")
	if pod.Spec.NodeSelector != nil || pod.Spec.Tolerations != nil {
		t.Errorf("scheduling should be empty, got %v / %v", pod.Spec.NodeSelector, pod.Spec.Tolerations)
	}
}

func TestAgentPodPlatformCA(t *testing.T) {
	for _, configMap := range []string{"", "platform-trust"} {
		spec := testAgentSpec()
		spec.PlatformCAConfigMap = configMap
		pod := spec.Pod("alice")
		var volume, mount, env bool
		for _, v := range pod.Spec.Volumes {
			if v.Name == PlatformCAVolume {
				volume = true
				cm := v.ConfigMap
				if cm == nil || cm.Name != configMap || len(cm.Items) != 1 ||
					cm.Items[0].Key != "ca.crt" || cm.Items[0].Path != "ca.crt" {
					t.Fatalf("unexpected CA projection: %+v", cm)
				}
			}
		}
		c := containerByName(t, pod, "supervisor")
		for _, m := range c.VolumeMounts {
			if m.Name == PlatformCAVolume {
				mount = true
				if !m.ReadOnly || m.MountPath != "/etc/cubestack-ca" || m.SubPath != "" {
					t.Fatalf("expected a read-only directory mount, got %+v", m)
				}
			}
		}
		for _, e := range c.Env {
			if e.Name == "NODE_EXTRA_CA_CERTS" {
				env = true
				if e.Value != "/etc/cubestack-ca/ca.crt" {
					t.Fatalf("unexpected CA path %q", e.Value)
				}
			}
		}
		enabled := configMap != ""
		if volume != enabled || mount != enabled || env != enabled {
			t.Fatalf("CA enabled=%v, volume=%v mount=%v env=%v", enabled, volume, mount, env)
		}
	}
}

// containerByName returns the named container from the rendered pod.
func containerByName(t *testing.T, pod *corev1.Pod, name string) corev1.Container {
	t.Helper()
	for _, c := range pod.Spec.InitContainers {
		if c.Name == name {
			return c
		}
	}
	for _, c := range pod.Spec.Containers {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("container %q not found in pod %q", name, pod.Name)
	return corev1.Container{}
}

// assertNonPrivilegedContainer checks the per-container baseline fields every
// runtime container must carry (design §6: non-root, no privilege escalation,
// drop ALL capabilities, read-only root filesystem).
func assertNonPrivilegedContainer(t *testing.T, c corev1.Container) {
	t.Helper()
	if c.SecurityContext == nil {
		t.Fatalf("container %q: SecurityContext is nil", c.Name)
	}
	sc := c.SecurityContext
	if sc.RunAsNonRoot == nil || !*sc.RunAsNonRoot {
		t.Errorf("container %q: RunAsNonRoot not set to true", c.Name)
	}
	if sc.RunAsUser == nil || *sc.RunAsUser != 1000 {
		t.Errorf("container %q: RunAsUser = %v, want 1000", c.Name, sc.RunAsUser)
	}
	if sc.RunAsGroup == nil || *sc.RunAsGroup != 1000 {
		t.Errorf("container %q: RunAsGroup = %v, want 1000", c.Name, sc.RunAsGroup)
	}
	if sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation {
		t.Errorf("container %q: AllowPrivilegeEscalation not set to false", c.Name)
	}
	if sc.ReadOnlyRootFilesystem == nil || !*sc.ReadOnlyRootFilesystem {
		t.Errorf("container %q: ReadOnlyRootFilesystem not set to true", c.Name)
	}
	if sc.Capabilities == nil {
		t.Fatalf("container %q: Capabilities is nil", c.Name)
	}
	dropAll := false
	for _, cap := range sc.Capabilities.Drop {
		if cap == "ALL" {
			dropAll = true
			break
		}
	}
	if !dropAll {
		t.Errorf("container %q: Capabilities.Drop does not include ALL", c.Name)
	}
}

// TestPodForSecurityBaseline verifies every runtime container of a rendered
// instance Pod carries the design §6 minimum-privilege baseline: non-root,
// seccomp RuntimeDefault, drop ALL capabilities, no privilege escalation, and
// a read-only root filesystem.
func TestPodForSecurityBaseline(t *testing.T) {
	pod := testAgentSpec().PodFor("agent-alice", "alice", "data-alice", "agent-alice")

	psc := pod.Spec.SecurityContext
	if psc == nil {
		t.Fatal("pod SecurityContext is nil")
	}
	if psc.RunAsNonRoot == nil || !*psc.RunAsNonRoot {
		t.Error("pod RunAsNonRoot not set to true")
	}
	if psc.SeccompProfile == nil || psc.SeccompProfile.Type != corev1.SeccompProfileTypeRuntimeDefault {
		t.Errorf("pod SeccompProfile = %+v, want RuntimeDefault", psc.SeccompProfile)
	}

	// seed-workspace is an InitContainer (writes only to the mounted PVC).
	assertNonPrivilegedContainer(t, containerByName(t, pod, "seed-workspace"))
	assertNonPrivilegedContainer(t, containerByName(t, pod, "supervisor"))

	// The seed must not clobber what the agent wrote: only missing files are
	// copied (OpenClaw's own workspace bootstrap does the same with
	// writeFileIfMissing). A plain `cp -a` would overwrite AGENTS.md and SOUL.md
	// on every pod start.
	seed := containerByName(t, pod, "seed-workspace")
	if len(seed.Command) != 3 || !strings.Contains(seed.Command[2], "cp -a -n ") {
		t.Errorf("seed-workspace must copy only missing files, got %q", seed.Command)
	}
}

// TestPodForImagePullPolicy verifies the operator's configured pull policy is
// stamped onto both runtime containers. The agent image tag is :latest by
// default, and Kubernetes defaults an empty imagePullPolicy to Always for that
// tag -- which sends every agent Pod to the registry even on a kind cluster
// that just side-loaded the image, so the local run tests a different image
// than the one just built (issue #198).
func TestPodForImagePullPolicy(t *testing.T) {
	for _, want := range []corev1.PullPolicy{corev1.PullIfNotPresent, corev1.PullAlways} {
		spec := testAgentSpec()
		spec.PullPolicy = want
		pod := spec.PodFor("agent-alice", "alice", "data-alice", "agent-alice")

		// seed-workspace is an InitContainer, supervisor a Container: both run
		// the agent image, so both must honor the policy.
		for _, name := range []string{"seed-workspace", "supervisor"} {
			if got := containerByName(t, pod, name).ImagePullPolicy; got != want {
				t.Errorf("container %s: ImagePullPolicy = %q, want %q", name, got, want)
			}
		}
	}
}

// TestPodForResourceLimits verifies the supervisor container declares resource
// requests and limits so the pod is scheduleable and bounded.
func TestPodForResourceLimits(t *testing.T) {
	pod := testAgentSpec().PodFor("agent-alice", "alice", "data-alice", "agent-alice")

	want := []struct {
		name     string
		requests map[corev1.ResourceName]string
		limits   map[corev1.ResourceName]string
	}{
		{
			name:     "supervisor",
			requests: map[corev1.ResourceName]string{corev1.ResourceCPU: "100m", corev1.ResourceMemory: "512Mi"},
			limits:   map[corev1.ResourceName]string{corev1.ResourceCPU: "1", corev1.ResourceMemory: "2Gi"},
		},
	}

	for _, tc := range want {
		c := containerByName(t, pod, tc.name)
		for name, wantStr := range tc.requests {
			got, ok := c.Resources.Requests[name]
			if !ok || got.Cmp(resource.MustParse(wantStr)) != 0 {
				t.Errorf("container %q: Requests[%s] = %v, want %s", tc.name, name, got.String(), wantStr)
			}
		}
		for name, wantStr := range tc.limits {
			got, ok := c.Resources.Limits[name]
			if !ok || got.Cmp(resource.MustParse(wantStr)) != 0 {
				t.Errorf("container %q: Limits[%s] = %v, want %s", tc.name, name, got.String(), wantStr)
			}
		}
	}
}

// TestPodForGatewayCache verifies the supervisor container gets a writable
// emptyDir at /home/node/.cache: the OpenClaw gateway (>= 2026.8.1) keeps its
// SQLite worker cache under ~/.cache and hard-fails to start when the dir is
// read-only, which it is by default under the container's readOnlyRootFilesystem.
func TestPodForGatewayCache(t *testing.T) {
	pod := testAgentSpec().PodFor("agent-alice", "alice", "data-alice", "agent-alice")

	sc := containerByName(t, pod, "supervisor")
	var cacheMount *corev1.VolumeMount
	for i := range sc.VolumeMounts {
		if sc.VolumeMounts[i].MountPath == "/home/node/.cache" {
			cacheMount = &sc.VolumeMounts[i]
			break
		}
	}
	if cacheMount == nil {
		t.Fatal("supervisor: no mount at /home/node/.cache (gateway cache dir)")
	}

	var cacheVol *corev1.Volume
	for i := range pod.Spec.Volumes {
		if pod.Spec.Volumes[i].Name == cacheMount.Name {
			cacheVol = &pod.Spec.Volumes[i]
			break
		}
	}
	if cacheVol == nil {
		t.Fatalf("supervisor: mount %q has no matching volume", cacheMount.Name)
	}
	if cacheVol.EmptyDir == nil {
		t.Errorf("volume %q is not an emptyDir", cacheMount.Name)
	}
}

// TestPodForDualKubeconfig verifies the issue #19 dual-kubeconfig layout: the
// default ~/.kube/config always mounts the per-user kubeconfig Secret (issue
// #100 removed the SA placeholder fallback), the platform (agent-kubeconfig) is
// mounted on a secondary discovery path, and both paths are exposed as env so
// the schema-discovery skill can pass --kubeconfig.
func TestPodForDualKubeconfig(t *testing.T) {
	pod := testAgentSpec().PodFor("agent-alice", "alice", "data-alice", "agent-alice")

	assertKubeconfigVol(t, pod, "kubeconfig", UserKubeconfigSecretFor("alice"), UserKubeconfigPath)
	assertKubeconfigVol(t, pod, "platform-kubeconfig", KubeconfigSecretName, PlatformKubeconfigPath)
	assertKubeconfigEnv(t, pod, UserKubeconfigEnv, UserKubeconfigPath)
	assertKubeconfigEnv(t, pod, PlatformKubeconfigEnv, PlatformKubeconfigPath)
}

// assertKubeconfigVol finds a Secret volume by name, checks its SecretName and
// that the supervisor mounts it (SubPath config) at wantPath.
func assertKubeconfigVol(t *testing.T, pod *corev1.Pod, volName, wantSecret, wantPath string) {
	t.Helper()
	var vol *corev1.Volume
	for i := range pod.Spec.Volumes {
		if pod.Spec.Volumes[i].Name == volName {
			vol = &pod.Spec.Volumes[i]
			break
		}
	}
	if vol == nil {
		t.Fatalf("pod has no volume %q", volName)
	}
	if vol.Secret == nil || vol.Secret.SecretName != wantSecret {
		t.Errorf("volume %q secret = %+v, want %q", volName, vol.Secret, wantSecret)
	}
	found := false
	for _, c := range pod.Spec.Containers {
		for _, m := range c.VolumeMounts {
			if m.Name == volName && m.MountPath == wantPath && m.SubPath == "config" {
				found = true
			}
		}
	}
	if !found {
		t.Errorf("volume %q not mounted at %s (subPath config)", volName, wantPath)
	}
}

// TestPodForNamespaceRelativeAPIURL pins issue #172: the supervisor's platform
// API URL must be derived from the Pod's OWN namespace (downward API), never
// from a hardcoded one. The chart is installable into any namespace, so a URL
// that assumes `cubepilot` leaves every agent Pod unreachable (and therefore
// never Ready) on every other install.
func TestPodForNamespaceRelativeAPIURL(t *testing.T) {
	pod := testAgentSpec().PodFor("agent-alice", "alice", "data-alice", "agent-alice")
	env := containerByName(t, pod, "supervisor").Env

	nsIdx, urlIdx := -1, -1
	for i, e := range env {
		switch e.Name {
		case PodNamespaceEnv:
			nsIdx = i
			fr := e.ValueFrom
			if fr == nil || fr.FieldRef == nil || fr.FieldRef.FieldPath != "metadata.namespace" {
				t.Errorf("env %s = %+v, want a downward-API fieldRef to metadata.namespace", e.Name, fr)
			}
		case APIURLEnv:
			urlIdx = i
			want := "http://" + APIServiceName + ".$(" + PodNamespaceEnv + ").svc:" + strconv.Itoa(APIServicePort)
			if e.Value != want {
				t.Errorf("env %s = %q, want %q", e.Name, e.Value, want)
			}
		}
	}
	if nsIdx < 0 {
		t.Fatalf("supervisor container has no env %s", PodNamespaceEnv)
	}
	if urlIdx < 0 {
		t.Fatalf("supervisor container has no env %s", APIURLEnv)
	}
	// The kubelet only expands $(VAR) references to env vars declared EARLIER in
	// the list, so POD_NAMESPACE must precede CUBEPILOT_API_URL.
	if nsIdx > urlIdx {
		t.Errorf("env order: %s (index %d) must precede %s (index %d) for $(%s) to expand",
			PodNamespaceEnv, nsIdx, APIURLEnv, urlIdx, PodNamespaceEnv)
	}
}

// assertKubeconfigEnv checks the supervisor carries a kubeconfig-path env var.
func assertKubeconfigEnv(t *testing.T, pod *corev1.Pod, envName, want string) {
	t.Helper()
	for _, c := range pod.Spec.Containers {
		for _, e := range c.Env {
			if e.Name == envName {
				if e.Value != want {
					t.Errorf("env %s = %q, want %q", envName, e.Value, want)
				}
				return
			}
		}
	}
	t.Errorf("container supervisor has no env %s", envName)
}
