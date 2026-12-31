package controller

import (
	"context"
	"fmt"
	"reflect"
	"sort"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	"github.com/suanova/cubepilot/internal/api/v1alpha1"
	"github.com/suanova/cubepilot/internal/config"
	"github.com/suanova/cubepilot/internal/k8s"
)

const (
	testInstanceName = "zhang-wei-cubepilot"
	testPodName      = "agent-zhang-wei-cubepilot"
	testPVCName      = "data-zhang-wei-cubepilot"
	testNamespace    = "cubepilot"

	// testInstanceUID is the API-server-assigned identity the controller's
	// ownership checks compare generated objects against. The fake client keeps
	// whatever UID an object is seeded with, so resources marked with
	// ownByTestInstance are recognized as this instance's own.
	testInstanceUID = types.UID("0f8f0d5a-4a0e-4f4e-9d6a-1f2c3b4a5c6d")
)

func testAgentCfg() config.Config {
	return config.Config{
		Namespace:    testNamespace,
		AgentImage:   "harbor.isuanova.com/suanova/cubepilot-openclaw:test",
		GatewayToken: "test-gateway-token",
		AgentPort:    18789,
		// Deliberately not config.Load's IfNotPresent default: the Pod must
		// carry whatever the operator was configured with, so a hardcoded
		// policy cannot satisfy the assertion (issue #198).
		AgentImagePullPolicy: "Always",
	}
}

func testTemplate() *v1alpha1.AgentTemplate {
	return &v1alpha1.AgentTemplate{
		ObjectMeta: metav1.ObjectMeta{Name: "cubepilot", Namespace: testNamespace},
		Spec:       v1alpha1.AgentTemplateSpec{Runtime: v1alpha1.RuntimeOpenClaw},
	}
}

func testInstance() *v1alpha1.AgentInstance {
	return &v1alpha1.AgentInstance{
		ObjectMeta: metav1.ObjectMeta{Name: testInstanceName, UID: testInstanceUID},
		Spec: v1alpha1.AgentInstanceSpec{
			TemplateRef: "cubepilot",
			Owner:       "zhang.wei",
		},
	}
}

// ownByTestInstance marks objs as owned by the test instance the way Reconcile
// binds the resources it creates: a controller owner reference to the
// AgentInstance, with BlockOwnerDeletion left false (see
// AgentInstanceReconciler.setInstanceOwner). A resource seeded without it is
// foreign -- which is what the ownership tests deliberately exercise.
func ownByTestInstance(t *testing.T, scheme *runtime.Scheme, objs ...client.Object) {
	t.Helper()
	owner := testInstance()
	for _, obj := range objs {
		if err := controllerutil.SetControllerReference(owner, obj, scheme, controllerutil.WithBlockOwnerDeletion(false)); err != nil {
			t.Fatalf("set controller reference on %T %s: %v", obj, obj.GetName(), err)
		}
	}
}

// agentSpec returns the k8s.AgentSpec the controller uses to build resources
// for the test instance (mirrors AgentInstanceReconciler.Reconcile).
func agentSpec() k8s.AgentSpec {
	return k8s.AgentSpec{
		Namespace:    testNamespace,
		Image:        testAgentCfg().AgentImage,
		PullPolicy:   corev1.PullPolicy(testAgentCfg().AgentImagePullPolicy),
		GatewayToken: testAgentCfg().GatewayToken,
		Port:         int32(testAgentCfg().AgentPort),
		AgentUser:    "zhang.wei",
	}
}

// testClientBuilder returns the fake-client builder the controller tests share:
// the operator reconciles the per-user kubeconfig Secrets (issue #19 Option B),
// so the platform (agent-kubeconfig) and the test owner's per-user Secret are
// seeded too and Reconcile does not requeue on a missing Secret. The status
// subresource is enabled for the platform types the tests write status to.
func testClientBuilder(scheme *runtime.Scheme, objs ...client.Object) *fake.ClientBuilder {
	secrets := []client.Object{
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: k8s.KubeconfigSecretName, Namespace: testNamespace},
			Data:       map[string][]byte{"config": []byte("platform-kubeconfig")},
		},
		&corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: k8s.UserKubeconfigSecretFor("zhang.wei"), Namespace: testNamespace},
			Data:       map[string][]byte{"config": []byte("user-kubeconfig")},
		},
	}
	objs = append(objs, secrets...)
	return fake.NewClientBuilder().
		WithScheme(scheme).
		WithStatusSubresource(&v1alpha1.AgentInstance{}, &v1alpha1.AgentTemplate{}).
		WithObjects(objs...)
}

func newTestReconciler(t *testing.T, objs ...client.Object) (*AgentInstanceReconciler, client.Client) {
	t.Helper()
	scheme := testScheme(t)
	cl := testClientBuilder(scheme, objs...).Build()
	r := &AgentInstanceReconciler{Client: cl, Scheme: scheme, Cfg: testAgentCfg()}
	return r, cl
}

func reconcileInstance(r *AgentInstanceReconciler, t *testing.T) {
	t.Helper()
	if _, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: testInstanceName},
	}); err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
}

// provisionInstance reconciles twice: the first pass adds the finalizer and
// returns, the second provisions.
func provisionInstance(r *AgentInstanceReconciler, t *testing.T) {
	t.Helper()
	reconcileInstance(r, t)
	reconcileInstance(r, t)
}

// kubeconfigRevForTest mirrors Reconcile's kubeconfig-revision annotation: it
// reads the seeded kubeconfig Secrets (fake client assigns resourceVersion 999)
// so a test-seeded "already converged" Pod carries the exact annotation the
// controller computes.
func kubeconfigRevForTest(t *testing.T, cl client.Client) string {
	t.Helper()
	var us, ps corev1.Secret
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: k8s.UserKubeconfigSecretFor("zhang.wei")}, &us); err != nil {
		t.Fatalf("get user kubeconfig secret: %v", err)
	}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: k8s.KubeconfigSecretName}, &ps); err != nil {
		t.Fatalf("get platform kubeconfig secret: %v", err)
	}
	return k8s.UserKubeconfigSecretFor("zhang.wei") + "@" + us.ResourceVersion + "|" + k8s.KubeconfigSecretName + "@" + ps.ResourceVersion
}

// TestAgentInstanceReconcileProvisions verifies one Reconcile creates the
// data PVC, the gateway Service and the agent Pod, reports the instance as
// Creating while the pod is provisioning, and that a second Reconcile is
// idempotent (no duplicate resources, no status write amplification).
func TestAgentInstanceReconcileProvisions(t *testing.T) {
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	provisionInstance(r, t)

	// PVC / Service / Pod created.
	var pvc corev1.PersistentVolumeClaim
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPVCName}, &pvc); err != nil {
		t.Errorf("data pvc not created: %v", err)
	}
	var svc corev1.Service
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &svc); err != nil {
		t.Errorf("gateway service not created: %v", err)
	}
	var pod corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &pod); err != nil {
		t.Errorf("pod not created: %v", err)
	}
	// Both containers run the agent image, so both carry the operator's
	// configured pull policy (issue #198).
	for _, cs := range [][]corev1.Container{pod.Spec.InitContainers, pod.Spec.Containers} {
		for _, c := range cs {
			if want := corev1.PullPolicy(testAgentCfg().AgentImagePullPolicy); c.ImagePullPolicy != want {
				t.Errorf("container %s: ImagePullPolicy = %q, want %q", c.Name, c.ImagePullPolicy, want)
			}
		}
	}

	// Pod not ready yet -> Creating, with the resource names in status.
	var inst v1alpha1.AgentInstance
	if err := cl.Get(context.Background(), types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatalf("get instance: %v", err)
	}
	if inst.Status.Phase != v1alpha1.InstanceCreating {
		t.Errorf("phase = %q, want %q", inst.Status.Phase, v1alpha1.InstanceCreating)
	}
	if inst.Status.PodName != testPodName || inst.Status.PVCName != testPVCName || inst.Status.ServiceName != testPodName {
		t.Errorf("status names = pod %q pvc %q svc %q", inst.Status.PodName, inst.Status.PVCName, inst.Status.ServiceName)
	}

	// Idempotent: a second Reconcile must not duplicate resources or rewrite
	// status (no write amplification on the periodic requeue). resourceVersion
	// is the direct evidence -- a status write bumps it -- where the old
	// assertion inferred the same thing from a field the write happened to set.
	rvBefore := inst.ResourceVersion
	reconcileInstance(r, t)
	var pods corev1.PodList
	if err := cl.List(context.Background(), &pods); err != nil {
		t.Fatal(err)
	}
	if len(pods.Items) != 1 {
		t.Errorf("pods after re-reconcile = %d, want 1 (idempotent)", len(pods.Items))
	}
	var inst2 v1alpha1.AgentInstance
	if err := cl.Get(context.Background(), types.NamespacedName{Name: testInstanceName}, &inst2); err != nil {
		t.Fatal(err)
	}
	if inst2.ResourceVersion != rvBefore {
		t.Errorf("status rewritten on no-change reconcile (resourceVersion %s -> %s)", rvBefore, inst2.ResourceVersion)
	}
}

// TestAgentInstanceReconcilePodUsesAgentLogLevel pins the source of the level
// the Pod carries: it must be the operator's AgentLogLevel, never its own
// LogLevel. The supervisor's client-go calls read Secrets, so wiring the wrong
// field would silently widen the credential surface with no test to catch it.
func TestAgentInstanceReconcilePodUsesAgentLogLevel(t *testing.T) {
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	r.Cfg.LogLevel = 3
	r.Cfg.AgentLogLevel = 7
	provisionInstance(r, t)

	var pod corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &pod); err != nil {
		t.Fatalf("pod not created: %v", err)
	}
	for _, c := range pod.Spec.Containers {
		found := false
		for _, env := range c.Env {
			if env.Name != "CUBEPILOT_LOG_LEVEL" {
				continue
			}
			found = true
			if env.Value != "7" {
				t.Errorf("container %s: CUBEPILOT_LOG_LEVEL = %q, want %q (AgentLogLevel, not LogLevel)", c.Name, env.Value, "7")
			}
		}
		// Without this the test passes when the variable is absent entirely:
		// the inner loop simply never matches, and the supervisor would fall
		// back to its own default of 0.
		if !found {
			t.Errorf("container %s: CUBEPILOT_LOG_LEVEL is missing", c.Name)
		}
	}
}

// TestAgentInstanceReconcileReady verifies a Ready Pod transitions the
// instance to status.phase = Ready (AC: creating an instance -> Ready).
func TestAgentInstanceReconcileReady(t *testing.T) {
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	spec := agentSpec()
	spec.UserKubeconfigSecret = k8s.UserKubeconfigSecretFor("zhang.wei")
	readyPod := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
	readyPod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
	// Match the kubeconfig-revision annotation Reconcile sets so the seeded
	// "already converged" pod is not seen as drifted and recreated.
	readyPod.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: kubeconfigRevForTest(t, cl)}
	ownByTestInstance(t, r.Scheme, readyPod)
	if err := cl.Create(context.Background(), readyPod); err != nil {
		t.Fatalf("create ready pod: %v", err)
	}
	provisionInstance(r, t)

	var inst v1alpha1.AgentInstance
	if err := cl.Get(context.Background(), types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatal(err)
	}
	if inst.Status.Phase != v1alpha1.InstanceReady {
		t.Errorf("phase = %q, want %q", inst.Status.Phase, v1alpha1.InstanceReady)
	}
	if inst.Status.Message != "instance ready" {
		t.Errorf("message = %q, want %q", inst.Status.Message, "instance ready")
	}
}

// makeReadyPod seeds an already-converged Ready Pod for the test instance (mirrors
// TestAgentInstanceReconcileReady) so Reconcile reports phase Ready.
func makeReadyPod(t *testing.T, r *AgentInstanceReconciler, cl client.Client) {
	t.Helper()
	spec := agentSpec()
	spec.UserKubeconfigSecret = k8s.UserKubeconfigSecretFor("zhang.wei")
	p := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
	p.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
	p.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: kubeconfigRevForTest(t, cl)}
	ownByTestInstance(t, r.Scheme, p)
	if err := cl.Create(context.Background(), p); err != nil {
		t.Fatalf("create ready pod: %v", err)
	}
	provisionInstance(r, t)
}

// TestModelConfiguredCondition verifies the ModelConfigured status condition
// (issue #117): it is decoupled from the pod lifecycle -- a Ready instance
// reports False while its template has no usable provider, and True once a keyed
// provider's credential Secret exists. A keyed provider without its Secret (or
// an empty provider list) reports False with a user-facing message.
func TestModelConfiguredCondition(t *testing.T) {
	keyedModel := func() *v1alpha1.AgentTemplate {
		tpl := testTemplate()
		tpl.Spec.Providers = []v1alpha1.TemplateProviderSpec{{
			Name:          "platform",
			Endpoint:      "https://api.deepseek.com",
			CredentialRef: &corev1.LocalObjectReference{Name: "cubepilot-llm"},
			Models:        []string{"deepseek-v4-flash"},
		}}
		return tpl
	}
	getCond := func(t *testing.T, cl client.Client) *metav1.Condition {
		t.Helper()
		var inst v1alpha1.AgentInstance
		if err := cl.Get(context.Background(), types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(inst.Status.Conditions, modelConfiguredCondition)
	}

	t.Run("ready without any model reports not-configured", func(t *testing.T) {
		r, cl := newTestReconciler(t, testTemplate(), testInstance())
		makeReadyPod(t, r, cl)
		cond := getCond(t, cl)
		if cond == nil {
			t.Fatal("ModelConfigured condition missing")
		}
		if cond.Status != metav1.ConditionFalse || cond.Reason != reasonNoModelConfigured {
			t.Errorf("condition = %s (%s), want False (%s)", cond.Status, cond.Reason, reasonNoModelConfigured)
		}
		if cond.Message == "" {
			t.Error("no-model condition should carry a user-facing message")
		}
	})

	t.Run("keyed model with credential secret reports configured", func(t *testing.T) {
		cred := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "cubepilot-llm", Namespace: testNamespace},
			Data:       map[string][]byte{"apiKey": []byte("sk-test")},
		}
		r, cl := newTestReconciler(t, keyedModel(), testInstance(), cred)
		makeReadyPod(t, r, cl)
		cond := getCond(t, cl)
		if cond == nil {
			t.Fatal("ModelConfigured condition missing")
		}
		if cond.Status != metav1.ConditionTrue || cond.Reason != reasonModelConfigured {
			t.Errorf("condition = %s (%s), want True (%s)", cond.Status, cond.Reason, reasonModelConfigured)
		}
	})

	t.Run("keyed model without its secret reports not-configured", func(t *testing.T) {
		r, cl := newTestReconciler(t, keyedModel(), testInstance())
		makeReadyPod(t, r, cl)
		cond := getCond(t, cl)
		if cond == nil {
			t.Fatal("ModelConfigured condition missing")
		}
		if cond.Status != metav1.ConditionFalse || cond.Reason != reasonNoModelConfigured {
			t.Errorf("condition = %s (%s), want False (%s)", cond.Status, cond.Reason, reasonNoModelConfigured)
		}
	})

	t.Run("condition flips when a model is added after Ready", func(t *testing.T) {
		r, cl := newTestReconciler(t, testTemplate(), testInstance())
		makeReadyPod(t, r, cl)
		if cond := getCond(t, cl); cond == nil || cond.Status != metav1.ConditionFalse {
			t.Fatalf("expected False before any model, got %v", cond)
		}
		// Add a keyed model + its credential Secret, then reconcile again.
		var tpl v1alpha1.AgentTemplate
		if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: "cubepilot"}, &tpl); err != nil {
			t.Fatal(err)
		}
		tpl.Spec.Providers = []v1alpha1.TemplateProviderSpec{{
			Name:          "platform",
			Endpoint:      "https://api.deepseek.com",
			CredentialRef: &corev1.LocalObjectReference{Name: "cubepilot-llm"},
			Models:        []string{"deepseek-v4-flash"},
		}}
		if err := cl.Update(context.Background(), &tpl); err != nil {
			t.Fatalf("update template with provider: %v", err)
		}
		cred := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "cubepilot-llm", Namespace: testNamespace},
			Data:       map[string][]byte{"apiKey": []byte("sk-test")},
		}
		if err := cl.Create(context.Background(), cred); err != nil {
			t.Fatalf("create credential secret: %v", err)
		}
		reconcileInstance(r, t)
		if cond := getCond(t, cl); cond == nil || cond.Status != metav1.ConditionTrue {
			t.Errorf("condition after adding model = %v, want True", cond)
		}
	})
}

// TestAgentInstanceWaitsForUserIdentity verifies the controller does NOT
// provision the Pod with a placeholder (shared SA) identity while the per-user
// kubeconfig Secret is still being minted by the bootstrap (issue #19/#96). A
// Pod born without the user Secret used to be deleted ~60s later, once the
// Secret landed, and restarted -- cutting any in-flight chat (issue #100).
// Instead the reconcile waits (requeue) and the first-and-only Pod mounts the
// user kubeconfig, so the periodic reconcile sees no drift.
func TestAgentInstanceWaitsForUserIdentity(t *testing.T) {
	scheme := testScheme(t)
	// The per-user kubeconfig Secret is deliberately absent: the builtin
	// bootstrap mints it asynchronously (SA token -> kubeconfig Secret).
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithStatusSubresource(&v1alpha1.AgentInstance{}, &v1alpha1.AgentTemplate{}).
		WithObjects(
			testTemplate(),
			testInstance(),
			&corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: k8s.KubeconfigSecretName, Namespace: testNamespace},
				Data:       map[string][]byte{"config": []byte("platform-kubeconfig")},
			},
		).
		Build()
	r := &AgentInstanceReconciler{Client: cl, Scheme: scheme, Cfg: testAgentCfg()}

	// Reconcile #1 adds the finalizer; #2 finds no per-user kubeconfig Secret
	// and must requeue (wait for the identity), not create a fallback Pod.
	reconcileInstance(r, t)
	res, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: testInstanceName},
	})
	if err != nil {
		t.Fatalf("Reconcile: %v", err)
	}
	if res.RequeueAfter <= 0 {
		t.Error("expected a requeue while the per-user kubeconfig Secret is absent")
	}
	// No instance resources are created while the identity is missing.
	for name, kind := range map[string]client.Object{
		testPodName: &corev1.Pod{},
		testPVCName: &corev1.PersistentVolumeClaim{},
	} {
		if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: name}, kind); !apierrors.IsNotFound(err) {
			t.Errorf("%T %s created while per-user kubeconfig Secret absent (err=%v); must wait, not fall back", kind, name, err)
		}
	}

	// The bootstrap mints the per-user kubeconfig Secret; the next reconcile
	// provisions the Pod with the user identity.
	if err := cl.Create(context.Background(), &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: k8s.UserKubeconfigSecretFor("zhang.wei"), Namespace: testNamespace},
		Data:       map[string][]byte{"config": []byte("user-kubeconfig")},
	}); err != nil {
		t.Fatalf("create per-user kubeconfig secret: %v", err)
	}
	reconcileInstance(r, t)

	var first corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &first); err != nil {
		t.Fatalf("pod not created once the identity is provisioned: %v", err)
	}
	defaultSecret := ""
	for _, v := range first.Spec.Volumes {
		if v.Name == "kubeconfig" && v.Secret != nil {
			defaultSecret = v.Secret.SecretName
		}
	}
	if defaultSecret != k8s.UserKubeconfigSecretFor("zhang.wei") {
		t.Errorf("default kubeconfig volume secret = %q, want the per-user Secret", defaultSecret)
	}

	// The periodic reconcile (~60s cadence) must see no drift: the annotation
	// recorded when the pod was created still matches the Secrets, so the Ready
	// pod is left alone -- no issue #100 redundant restart.
	reconcileInstance(r, t)
	var second corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &second); err != nil {
		t.Fatalf("pod deleted by a no-change reconcile (issue #100 drift): %v", err)
	}
	if second.UID != first.UID {
		t.Errorf("pod recreated on the periodic reconcile (uid %s -> %s); first provision must converge without a restart", first.UID, second.UID)
	}
}

// TestAgentInstanceReconcileSelfHeals verifies a Failed Pod is deleted and
// recreated by the controller (AC: pod failure self-heals; PVC persists).
func TestAgentInstanceReconcileSelfHeals(t *testing.T) {
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	spec := agentSpec()
	spec.UserKubeconfigSecret = k8s.UserKubeconfigSecretFor("zhang.wei")
	failedPod := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
	failedPod.Status.Phase = corev1.PodFailed
	// Match the kubeconfig-revision annotation Reconcile sets; the pod is
	// healed because it is Failed (explicit delete+recreate), not for drift.
	failedPod.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: kubeconfigRevForTest(t, cl)}
	ownByTestInstance(t, r.Scheme, failedPod)
	if err := cl.Create(context.Background(), failedPod); err != nil {
		t.Fatalf("create failed pod: %v", err)
	}
	// Reconcile #1 adds the finalizer; #2 sees the Failed pod, deletes it and
	// requeues WITHOUT re-creating in the same reconcile (deletion is async; a
	// same-name create would race the terminating pod with AlreadyExists). The
	// instance stays Failed while the pod is gone.
	provisionInstance(r, t)

	var inst v1alpha1.AgentInstance
	if err := cl.Get(context.Background(), types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatal(err)
	}
	if inst.Status.Phase != v1alpha1.InstanceFailed {
		t.Errorf("phase = %q, want %q while the failed pod is being replaced", inst.Status.Phase, v1alpha1.InstanceFailed)
	}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &corev1.Pod{}); !apierrors.IsNotFound(err) {
		t.Errorf("failed pod should be deleted and not re-created in the same reconcile (err=%v)", err)
	}

	// A later reconcile creates the replacement.
	reconcileInstance(r, t)
	var pod corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &pod); err != nil {
		t.Fatalf("fresh pod missing after heal: %v", err)
	}
	if pod.Status.Phase == corev1.PodFailed {
		t.Error("failed pod was not replaced")
	}

	var pvc corev1.PersistentVolumeClaim
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPVCName}, &pvc); err != nil {
		t.Errorf("data pvc missing after heal: %v", err)
	}
}

// seededIdentityObjects is userIdentityObjects without the kubeconfig Secret: the
// shared test client already seeds that one for the test user.
func seededIdentityObjects(namespace, user string) []client.Object {
	var out []client.Object
	for _, obj := range userIdentityObjects(namespace, user) {
		if obj.GetName() != k8s.UserKubeconfigSecretFor(user) {
			out = append(out, obj)
		}
	}
	return out
}

// TestAgentInstanceFinalizeRevokesTheLastIdentity is what makes the teardown's
// first command the revocation: deleting the user's last instance does not
// return until the identity behind it is gone, so the release can be removed
// next without leaving a credential nothing would revoke.
func TestAgentInstanceFinalizeRevokesTheLastIdentity(t *testing.T) {
	ctx := context.Background()
	inst := testInstance()
	inst.Finalizers = []string{finalizerName}
	objs := []client.Object{testTemplate(), inst}
	objs = append(objs, seededIdentityObjects(testNamespace, inst.Spec.Owner)...)
	r, cl := newTestReconciler(t, objs...)

	if err := cl.Delete(ctx, inst); err != nil {
		t.Fatalf("delete instance: %v", err)
	}
	reconcileInstance(r, t)

	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &v1alpha1.AgentInstance{}); !apierrors.IsNotFound(err) {
		t.Errorf("instance not released by its finalizer (err=%v)", err)
	}
	for _, obj := range userIdentityObjects(testNamespace, "zhang.wei") {
		if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), obj); !apierrors.IsNotFound(err) {
			t.Errorf("%T %s outlived the last instance (err=%v)", obj, obj.GetName(), err)
		}
	}
}

// TestAgentInstanceFinalizeKeepsTheIdentityAnotherInstanceUses: one of a user's
// two instances going must not revoke what the other one runs as.
func TestAgentInstanceFinalizeKeepsTheIdentityAnotherInstanceLives(t *testing.T) {
	ctx := context.Background()
	inst := testInstance()
	inst.Finalizers = []string{finalizerName}
	second := testInstance()
	second.Name = "zhang-wei-second"
	second.UID = types.UID("11111111-1111-1111-1111-111111111111")
	second.Namespace = testNamespace
	objs := []client.Object{testTemplate(), inst, second}
	objs = append(objs, seededIdentityObjects(testNamespace, inst.Spec.Owner)...)
	r, cl := newTestReconciler(t, objs...)

	if err := cl.Delete(ctx, inst); err != nil {
		t.Fatalf("delete instance: %v", err)
	}
	reconcileInstance(r, t)

	for _, obj := range userIdentityObjects(testNamespace, "zhang.wei") {
		if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
			t.Errorf("%T %s was revoked while another instance still uses it: %v", obj, obj.GetName(), err)
		}
	}
}

// TestAgentInstanceFinalizeToleratesAMissingIdentity: a finalizer that fails on
// nothing-to-delete would pin the instance (and its namespace) forever.
func TestAgentInstanceFinalizeToleratesAMissingIdentity(t *testing.T) {
	ctx := context.Background()
	inst := testInstance()
	inst.Finalizers = []string{finalizerName}
	r, cl := newTestReconciler(t, testTemplate(), inst)

	if err := cl.Delete(ctx, inst); err != nil {
		t.Fatalf("delete instance: %v", err)
	}
	reconcileInstance(r, t)

	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &v1alpha1.AgentInstance{}); !apierrors.IsNotFound(err) {
		t.Errorf("instance not released when there was no identity to revoke (err=%v)", err)
	}
}

// TestAgentInstanceOwnsItsGeneratedObjects pins the two guarantees the teardown
// rests on: the Pod, PVC and Service carry the controller owner reference the
// collector follows, and the instance carries the finalizer that holds the
// deletion until its owner's identity is revoked.
func TestAgentInstanceOwnsItsGeneratedObjects(t *testing.T) {
	ctx := context.Background()
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	provisionInstance(r, t)

	var live v1alpha1.AgentInstance
	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &live); err != nil {
		t.Fatalf("instance: %v", err)
	}
	if !controllerutil.ContainsFinalizer(&live, finalizerName) {
		t.Errorf("instance finalizers = %v, want %s: without it a delete returns before the identity is revoked", live.Finalizers, finalizerName)
	}

	for _, tc := range []struct {
		kind string
		name string
		new  func() client.Object
	}{
		{"data pvc", testPVCName, func() client.Object { return &corev1.PersistentVolumeClaim{} }},
		{"agent pod", testPodName, func() client.Object { return &corev1.Pod{} }},
		{"gateway service", testPodName, func() client.Object { return &corev1.Service{} }},
	} {
		obj := tc.new()
		if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: tc.name}, obj); err != nil {
			t.Fatalf("%s not created: %v", tc.kind, err)
		}
		ref := metav1.GetControllerOf(obj)
		if ref == nil {
			t.Errorf("%s %s has no controller owner reference: nothing would reclaim it when the instance is deleted", tc.kind, tc.name)
			continue
		}
		if ref.UID != live.UID {
			t.Errorf("%s %s owner uid = %q, want the instance's %q", tc.kind, tc.name, ref.UID, live.UID)
		}
		if ref.BlockOwnerDeletion != nil && *ref.BlockOwnerDeletion {
			t.Errorf("%s %s sets blockOwnerDeletion: deleting the instance would wait on this object", tc.kind, tc.name)
		}
	}
}

// TestAgentInstanceTerminatingIsNotProvisioned verifies a terminating instance
// is left alone. The finalizer below belongs to the test: the API server
// rejects a deleting object with none.
func TestAgentInstanceTerminatingIsNotProvisioned(t *testing.T) {
	ctx := context.Background()
	now := metav1.Now()
	inst := testInstance()
	inst.DeletionTimestamp = &now
	inst.Finalizers = []string{"test/dummy"}

	r, cl := newTestReconciler(t, testTemplate(), inst)
	reconcileInstance(r, t)

	for _, tc := range []struct {
		kind string
		name string
		obj  client.Object
	}{
		{"data pvc", testPVCName, &corev1.PersistentVolumeClaim{}},
		{"agent pod", testPodName, &corev1.Pod{}},
		{"gateway service", testPodName, &corev1.Service{}},
	} {
		if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: tc.name}, tc.obj); !apierrors.IsNotFound(err) {
			t.Errorf("%s created for a terminating instance (err=%v)", tc.kind, err)
		}
	}
}

// TestAgentInstanceReconcileDoesNotAdoptForeignPVC verifies the ownership rule
// on the data PVC: the name is derived from metadata.name, which the writer of
// the AgentInstance chooses, so a PVC already sitting under that name that is
// not this instance's must never be adopted. Adopting it would hand a
// stranger's volume to the instance and let finalize delete it later; the
// reconcile fails closed instead -- the instance goes Failed, the PVC keeps its
// owner and contents, and nothing is provisioned onto it.
func TestAgentInstanceReconcileDoesNotAdoptForeignPVC(t *testing.T) {
	ctx := context.Background()
	// A PVC belonging to something else: no controller owner reference.
	foreign := &corev1.PersistentVolumeClaim{
		ObjectMeta: metav1.ObjectMeta{Name: testPVCName, Namespace: testNamespace},
		Spec: corev1.PersistentVolumeClaimSpec{
			AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
			Resources: corev1.VolumeResourceRequirements{
				Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("5Gi")},
			},
		},
	}
	r, cl := newTestReconciler(t, testTemplate(), testInstance(), foreign)
	provisionInstance(r, t)

	var got corev1.PersistentVolumeClaim
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPVCName}, &got); err != nil {
		t.Fatalf("foreign pvc was deleted: %v", err)
	}
	if len(got.OwnerReferences) != 0 {
		t.Errorf("foreign pvc was adopted: ownerReferences = %v", got.OwnerReferences)
	}
	if size := got.Spec.Resources.Requests[corev1.ResourceStorage]; size.String() != "5Gi" {
		t.Errorf("foreign pvc was modified: storage = %s, want 5Gi", size.String())
	}

	// Nothing may be provisioned onto a volume the instance does not own.
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &corev1.Pod{}); !apierrors.IsNotFound(err) {
		t.Errorf("pod created on a foreign data pvc (err=%v)", err)
	}

	var inst v1alpha1.AgentInstance
	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatal(err)
	}
	if inst.Status.Phase != v1alpha1.InstanceFailed {
		t.Errorf("phase = %q, want %q", inst.Status.Phase, v1alpha1.InstanceFailed)
	}
	if !strings.Contains(inst.Status.Message, "not owned") {
		t.Errorf("status message = %q, want it to name the ownership failure so an operator can see why", inst.Status.Message)
	}
}

// TestAgentInstanceReconcileDoesNotReplaceForeignPod verifies the ownership rule
// on the Pod path, which is the destructive one: ensurePod deletes an existing
// Pod whose security fingerprint drifted. A Pod under the generated name that is
// not this instance's must not be deleted, even when it looks drifted -- the
// reconcile fails closed instead.
func TestAgentInstanceReconcileDoesNotReplaceForeignPod(t *testing.T) {
	ctx := context.Background()
	// A foreign Pod that *would* be deleted as drift: writable init-container
	// root filesystem and no supervisor resource limits.
	spec := agentSpec()
	foreign := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
	foreign.Spec.InitContainers[0].SecurityContext.ReadOnlyRootFilesystem = nil
	foreign.Spec.Containers[0].Resources = corev1.ResourceRequirements{}
	foreign.UID = types.UID("foreign-pod-uid")

	r, cl := newTestReconciler(t, testTemplate(), testInstance(), foreign)
	provisionInstance(r, t)

	var got corev1.Pod
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &got); err != nil {
		t.Fatalf("foreign pod was deleted: %v", err)
	}
	if got.UID != foreign.UID {
		t.Errorf("foreign pod was replaced (uid %s -> %s)", foreign.UID, got.UID)
	}
	if len(got.OwnerReferences) != 0 {
		t.Errorf("foreign pod was adopted: ownerReferences = %v", got.OwnerReferences)
	}

	var inst v1alpha1.AgentInstance
	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatal(err)
	}
	if inst.Status.Phase != v1alpha1.InstanceFailed {
		t.Errorf("phase = %q, want %q", inst.Status.Phase, v1alpha1.InstanceFailed)
	}
	if !strings.Contains(inst.Status.Message, "not owned") {
		t.Errorf("status message = %q, want it to name the ownership failure so an operator can see why", inst.Status.Message)
	}
}

// TestAgentInstanceReconcileDoesNotAdoptForeignService verifies the same rule on
// the Service path: an existing same-named Service that is not this instance's
// is left as it is (it is never rewritten to select this instance's Pod) and the
// reconcile fails closed.
func TestAgentInstanceReconcileDoesNotAdoptForeignService(t *testing.T) {
	ctx := context.Background()
	foreign := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: testPodName, Namespace: testNamespace},
		Spec:       corev1.ServiceSpec{Selector: map[string]string{"app": "someone-else"}},
	}

	r, cl := newTestReconciler(t, testTemplate(), testInstance(), foreign)
	provisionInstance(r, t)

	var got corev1.Service
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &got); err != nil {
		t.Fatalf("foreign service was deleted: %v", err)
	}
	if len(got.OwnerReferences) != 0 {
		t.Errorf("foreign service was adopted: ownerReferences = %v", got.OwnerReferences)
	}
	if got.Spec.Selector["app"] != "someone-else" {
		t.Errorf("foreign service was rewritten: selector = %v", got.Spec.Selector)
	}

	var inst v1alpha1.AgentInstance
	if err := cl.Get(ctx, types.NamespacedName{Name: testInstanceName}, &inst); err != nil {
		t.Fatal(err)
	}
	if inst.Status.Phase != v1alpha1.InstanceFailed {
		t.Errorf("phase = %q, want %q", inst.Status.Phase, v1alpha1.InstanceFailed)
	}
	if !strings.Contains(inst.Status.Message, "not owned") {
		t.Errorf("status message = %q, want it to name the ownership failure so an operator can see why", inst.Status.Message)
	}
}

// TestEnsurePodRecreatesOnSecurityDrift verifies a Pod whose immutable security
// spec (image, security context, resource limits) drifted is deleted and
// recreated so it converges on the current baseline -- e.g. an instance Pod
// created before the operator gained the design §6 baseline
// (readOnlyRootFilesystem, resource limits) is rolled onto it. Mirrors the
// failed-Pod healing path.
func TestEnsurePodRecreatesOnSecurityDrift(t *testing.T) {
	spec := agentSpec()
	desired := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)

	r, cl := newTestReconciler(t)
	ownByTestInstance(t, r.Scheme, desired)

	// A pod created before the baseline landed: writable init-container root
	// filesystem and no resource limits on the supervisor.
	stale := desired.DeepCopy()
	stale.Spec.InitContainers[0].SecurityContext.ReadOnlyRootFilesystem = nil
	stale.Spec.Containers[0].Resources = corev1.ResourceRequirements{}

	if err := cl.Create(context.Background(), stale); err != nil {
		t.Fatalf("seed stale pod: %v", err)
	}
	ctx := context.Background()
	recreate, err := r.ensurePod(ctx, desired)
	if err != nil {
		t.Fatalf("ensurePod: %v", err)
	}
	if !recreate {
		t.Fatal("expected recreate=true on security drift")
	}
	// The drifted pod is deleted but NOT re-created in the same call (the old
	// pod is still terminating; a same-name create would race it with
	// AlreadyExists). A later reconcile creates the replacement.
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &corev1.Pod{}); !apierrors.IsNotFound(err) {
		t.Fatalf("drift should delete without immediate re-create; got err=%v", err)
	}
	if recreate, err := r.ensurePod(ctx, desired); err != nil || recreate {
		t.Fatalf("ensurePod (recreate): err=%v recreate=%v", err, recreate)
	}

	var got corev1.Pod
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &got); err != nil {
		t.Fatalf("get pod after drift: %v", err)
	}
	if got.Spec.InitContainers[0].SecurityContext == nil ||
		got.Spec.InitContainers[0].SecurityContext.ReadOnlyRootFilesystem == nil ||
		!*got.Spec.InitContainers[0].SecurityContext.ReadOnlyRootFilesystem {
		t.Error("pod not rolled onto baseline: init container root not read-only")
	}
	if got.Spec.Containers[0].Resources.Limits == nil {
		t.Error("pod not rolled onto baseline: supervisor resource limits missing")
	}
}

// TestEnsurePodRecreatesOnPullPolicyDrift pins issue #198: imagePullPolicy
// cannot be patched onto a running container, so a Pod left over from before
// the policy was configured must be recreated -- otherwise it keeps pulling
// (or skipping the pull) under the old policy forever, which on kind means the
// agent runs the registry image while the cluster has the freshly built one.
func TestEnsurePodRecreatesOnPullPolicyDrift(t *testing.T) {
	spec := agentSpec()
	desired := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)

	r, cl := newTestReconciler(t)
	ownByTestInstance(t, r.Scheme, desired)

	// A Pod created under the previous policy (IfNotPresent, what the kubelet
	// derives for the :local tag a kind run builds).
	stale := desired.DeepCopy()
	stale.Spec.InitContainers[0].ImagePullPolicy = corev1.PullIfNotPresent
	stale.Spec.Containers[0].ImagePullPolicy = corev1.PullIfNotPresent

	ctx := context.Background()
	if err := cl.Create(ctx, stale); err != nil {
		t.Fatalf("seed stale pod: %v", err)
	}
	recreate, err := r.ensurePod(ctx, desired)
	if err != nil {
		t.Fatalf("ensurePod: %v", err)
	}
	if !recreate {
		t.Fatal("expected recreate=true on pull-policy drift")
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &corev1.Pod{}); !apierrors.IsNotFound(err) {
		t.Fatalf("drift should delete without immediate re-create; got err=%v", err)
	}
}

// TestEnsurePodKubeconfigDriftDeleteDoesNotCreateInSameCall pins the observed
// bug (issue #98 chat e2e): on a fresh provision the mounted kubeconfig Secret's
// resourceVersion settles right after the Pod is created, so the first periodic
// reconcile sees a security-fingerprint drift. ensurePod must delete the pod and
// report recreate without immediately creating a same-name pod (AlreadyExists
// while the old one terminates), which used to strand the instance in a Failed
// heal loop.
func TestEnsurePodKubeconfigDriftDeleteDoesNotCreateInSameCall(t *testing.T) {
	ctx := context.Background()
	nsn := types.NamespacedName{Namespace: testNamespace, Name: testPodName}
	old := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Namespace: testNamespace, Name: testPodName,
			Annotations: map[string]string{k8s.KubeconfigRevisionAnnotation: "stale-rev"}},
		Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: "supervisor", Image: "img"}}},
	}
	desired := old.DeepCopy()
	desired.Annotations[k8s.KubeconfigRevisionAnnotation] = "rotated-rev"

	r, cl := newTestReconciler(t)
	// Both the existing and the desired pod must be the instance's own, or
	// ensurePod fails closed instead of reaching the drift comparison.
	ownByTestInstance(t, r.Scheme, old, desired)
	if err := cl.Create(ctx, old); err != nil {
		t.Fatalf("seed pod: %v", err)
	}

	recreate, err := r.ensurePod(ctx, desired)
	if err != nil {
		t.Fatalf("ensurePod: %v", err)
	}
	if !recreate {
		t.Fatal("expected recreate=true on kubeconfig fingerprint drift")
	}
	if err := cl.Get(ctx, nsn, &corev1.Pod{}); !apierrors.IsNotFound(err) {
		t.Fatalf("drift should delete without immediate re-create; got err=%v", err)
	}

	recreate, err = r.ensurePod(ctx, desired)
	if err != nil {
		t.Fatalf("ensurePod (create): %v", err)
	}
	if recreate {
		t.Fatal("expected recreate=false when creating a missing pod")
	}
	var got corev1.Pod
	if err := cl.Get(ctx, nsn, &got); err != nil {
		t.Fatalf("replacement pod not created: %v", err)
	}
	if got.Annotations[k8s.KubeconfigRevisionAnnotation] != "rotated-rev" {
		t.Errorf("replacement annotation = %q, want rotated-rev", got.Annotations[k8s.KubeconfigRevisionAnnotation])
	}
}

// TestEnsurePodDoesNotRecreateOnConfigDrift guards the in-place config reload
// design: config-derived spec fields (env) must never trigger a Pod delete --
// the supervisor applies config changes in place, so the Pod (and its
// sessions/PVC/IP) has to survive.
func TestEnsurePodDoesNotRecreateOnConfigDrift(t *testing.T) {
	spec := agentSpec()
	desired := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)

	r, cl := newTestReconciler(t)
	ownByTestInstance(t, r.Scheme, desired)

	existing := desired.DeepCopy()
	for i := range existing.Spec.Containers[0].Env {
		if existing.Spec.Containers[0].Env[i].Name == "OPENCLAW_HOME" {
			existing.Spec.Containers[0].Env[i].Value = "/home/other"
		}
	}
	existing.UID = types.UID("seed-uid")

	if err := cl.Create(context.Background(), existing); err != nil {
		t.Fatalf("seed pod: %v", err)
	}
	recreate, err := r.ensurePod(context.Background(), desired)
	if err != nil {
		t.Fatalf("ensurePod: %v", err)
	}
	if recreate {
		t.Error("config drift must not recreate the pod")
	}

	var got corev1.Pod
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPodName}, &got); err != nil {
		t.Fatalf("get pod: %v", err)
	}
	if got.UID != existing.UID {
		t.Errorf("pod was recreated on config drift (uid %s -> %s)", existing.UID, got.UID)
	}
}

// TestSecurityFingerprintKubeconfigRevision verifies an in-place kubeconfig
// Secret content change (same Secret name, new resourceVersion) changes the
// security fingerprint, so ensurePod recreates the Pod despite SubPath mounts.
func TestSecurityFingerprintKubeconfigRevision(t *testing.T) {
	build := func(rev string) *corev1.Pod {
		spec := agentSpec()
		spec.UserKubeconfigSecret = k8s.UserKubeconfigSecretFor("zhang.wei")
		pod := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
		pod.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: rev}
		return pod
	}
	if reflect.DeepEqual(securityFingerprint(build("u@1|p@1")), securityFingerprint(build("u@2|p@1"))) {
		t.Error("fingerprint unchanged when the user kubeconfig resourceVersion changes")
	}
	if !reflect.DeepEqual(securityFingerprint(build("u@2|p@1")), securityFingerprint(build("u@2|p@1"))) {
		t.Error("fingerprint should be stable for the same kubeconfig revision")
	}
}

func TestAgentCAChangesRecreateOnlyForTheMount(t *testing.T) {
	ca := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "platform-trust", Namespace: testNamespace},
		Data:       map[string]string{"ca.crt": "old"},
	}
	r, cl := newTestReconciler(t, testTemplate(), testInstance(), ca)
	provisionInstance(r, t)
	key := client.ObjectKey{Namespace: testNamespace, Name: testPodName}
	check := func(configMap string) {
		t.Helper()
		var pod corev1.Pod
		if err := cl.Get(t.Context(), key, &pod); err != nil {
			t.Fatal(err)
		}
		if got := securityFingerprint(&pod).PlatformCAConfigMap; got != configMap {
			t.Fatalf("CA ConfigMap = %q, want %q", got, configMap)
		}
	}
	changeMount := func(configMap string) {
		t.Helper()
		r.Cfg.PlatformCAConfigMap = configMap
		reconcileInstance(r, t)
		if err := cl.Get(t.Context(), key, &corev1.Pod{}); !apierrors.IsNotFound(err) {
			t.Fatalf("old Pod retained after mount change: %v", err)
		}
		reconcileInstance(r, t)
		check(configMap)
	}
	check("")
	changeMount(ca.Name)
	ca.Data["ca.crt"] = "new"
	if err := cl.Update(t.Context(), ca); err != nil {
		t.Fatal(err)
	}
	reconcileInstance(r, t)
	check(ca.Name) // Same mount, so no Pod deletion on rotation.
	changeMount("")
}

// TestAgentInstanceDataVolumeSizeReachesPVC verifies a configured
// dataVolume.size is applied to the data PVC (the default is 1Gi).
func TestAgentInstanceDataVolumeSizeReachesPVC(t *testing.T) {
	inst := testInstance()
	inst.Spec.DataVolume = &v1alpha1.DataVolumeSpec{Size: "2Gi"}

	r, cl := newTestReconciler(t, testTemplate(), inst)
	reconcileInstance(r, t)
	reconcileInstance(r, t)

	var pvc corev1.PersistentVolumeClaim
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPVCName}, &pvc); err != nil {
		t.Fatalf("data pvc not created: %v", err)
	}
	if got := pvc.Spec.Resources.Requests[corev1.ResourceStorage]; got.String() != "2Gi" {
		t.Errorf("pvc storage request = %s, want 2Gi", got.String())
	}
}

// TestAgentInstanceDataStorageClassReachesPVC verifies the operator's
// configured agent StorageClass is applied to the data PVC.
func TestAgentInstanceDataStorageClassReachesPVC(t *testing.T) {
	r, cl := newTestReconciler(t, testTemplate(), testInstance())
	r.Cfg.AgentDataStorageClass = "ceph-rbd-ephemeral"
	reconcileInstance(r, t)
	reconcileInstance(r, t)

	var pvc corev1.PersistentVolumeClaim
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: testNamespace, Name: testPVCName}, &pvc); err != nil {
		t.Fatalf("data pvc not created: %v", err)
	}
	if pvc.Spec.StorageClassName == nil || *pvc.Spec.StorageClassName != "ceph-rbd-ephemeral" {
		t.Errorf("pvc storageClassName = %v, want ceph-rbd-ephemeral", pvc.Spec.StorageClassName)
	}
}

// TestGeneratedNameBoundedAndDeterministic pins the name bound. AgentInstance
// metadata.name is accepted up to 253 characters, so "data-<name>" can be 258
// -- a name the API server rejects, and which the finalizer then tries to
// delete under that same impossible name. Generated names must be truncated,
// yet stay distinct for distinct inputs (truncation alone collides) and
// unchanged for names that already fit, so existing resources keep their names.
func TestGeneratedNameBoundedAndDeterministic(t *testing.T) {
	// Inputs that fit are returned unchanged: this is exactly what the
	// controller derived before the bound existed.
	if got := k8s.GeneratedName("data", testInstanceName); got != testPVCName {
		t.Errorf("GeneratedName(data, %s) = %q, want %q", testInstanceName, got, testPVCName)
	}
	if got := k8s.GeneratedName("agent", testInstanceName); got != testPodName {
		t.Errorf("GeneratedName(agent, %s) = %q, want %q", testInstanceName, got, testPodName)
	}

	// 253 characters is the longest metadata.name Kubernetes accepts.
	long := strings.Repeat("a", 253)
	for _, prefix := range []string{"data", "agent"} {
		got := k8s.GeneratedName(prefix, long)
		if len(got) > k8s.MaxResourceNameLen {
			t.Errorf("GeneratedName(%s, 253-char name) = %d characters, want <= %d", prefix, len(got), k8s.MaxResourceNameLen)
		}
		if errs := validation.IsDNS1123Subdomain(got); len(errs) > 0 {
			t.Errorf("GeneratedName(%s, 253-char name) = %q is not a valid DNS-1123 subdomain: %v", prefix, got, errs)
		}
		if got != k8s.GeneratedName(prefix, long) {
			t.Errorf("GeneratedName(%s, 253-char name) is not deterministic", prefix)
		}
		// Distinct long inputs must not collapse onto one name.
		other := k8s.GeneratedName(prefix, strings.Repeat("a", 252)+"b")
		if other == got {
			t.Errorf("two distinct 253-char names both produced %q", got)
		}
		// The readable head of the input survives the cut.
		if !strings.HasPrefix(got, prefix+"-aaa") {
			t.Errorf("GeneratedName(%s, 253-char name) = %q, want it to keep the input's head", prefix, got)
		}
	}
}

// TestAgentInstanceLongNameProvisions runs the whole lifecycle for a
// 253-character instance name -- the longest the API server accepts -- and
// asserts the platform bounds every generated name and binds each object to the
// instance, which is what reclaims them later.
func TestAgentInstanceLongNameProvisions(t *testing.T) {
	ctx := context.Background()
	longName := strings.Repeat("a", 253)
	inst := testInstance()
	inst.Name = longName

	r, cl := newTestReconciler(t, testTemplate(), inst)
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Name: longName},
		}); err != nil {
			t.Fatalf("Reconcile: %v", err)
		}
	}

	pvcName := k8s.GeneratedName("data", longName)
	podName := k8s.GeneratedName("agent", longName)
	// The Service is bounded to the tighter DNS-1035 label limit, so it is not
	// the pod name here.
	svcName := k8s.GeneratedServiceName("agent", longName)
	if len(pvcName) > k8s.MaxResourceNameLen || len(podName) > k8s.MaxResourceNameLen {
		t.Fatalf("generated names are unbounded: pvc %d, pod %d", len(pvcName), len(podName))
	}
	if len(svcName) > k8s.MaxServiceNameLen {
		t.Fatalf("generated service name is unbounded: %d > %d", len(svcName), k8s.MaxServiceNameLen)
	}
	var pvc corev1.PersistentVolumeClaim
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: pvcName}, &pvc); err != nil {
		t.Fatalf("data pvc not created under the bounded name %s: %v", pvcName, err)
	}
	var svc corev1.Service
	if err := cl.Get(ctx, types.NamespacedName{Namespace: testNamespace, Name: svcName}, &svc); err != nil {
		t.Fatalf("gateway service not created under the bounded name %s: %v", svcName, err)
	}
	// The bounded names are only useful if the objects carry them *and* are the
	// instance's: a name the platform truncates must still be bound to the
	// instance, or the truncated PVC would outlive it.
	for _, obj := range []struct {
		kind string
		obj  metav1.Object
	}{{"data pvc", &pvc}, {"gateway service", &svc}} {
		if ref := metav1.GetControllerOf(obj.obj); ref == nil || ref.UID != inst.UID {
			t.Errorf("%s is not owned by the instance (ref=%v)", obj.kind, ref)
		}
	}
}

// replacedObject emulates the one thing the fake client does not implement --
// the API server's delete precondition -- and uses it to stage the race the
// controller's ownership checks have to survive.
//
// It installs a client interceptor that
//
//   - swaps the object at target for a same-name, different-UID replacement
//     immediately after the Get that returned checkedUID. That Get is the
//     ownership check: from that point on the controller is holding an object
//     that no longer exists, while the name it will delete still resolves to
//     something nobody has vetted; and
//   - refuses a delete whose precondition UID is not the UID of the object it
//     is about to delete, answering 409 Conflict exactly as a real API server
//     does.
//
// The second half is what makes the race observable in a unit test: the fake
// client deletes by name/namespace alone and honours only a ResourceVersion
// precondition, so on its own it would destroy the replacement in the fixed and
// the broken code alike. With the emulation, a delete that is not bound to the
// object that was checked destroys the replacement -- which is exactly the bug.
type replacedObject struct {
	target     types.NamespacedName
	checkedUID types.UID
	// replacementUID is the identity the object at target takes over with.
	replacementUID types.UID

	// swaps counts the replacements staged (0 means the delete was never
	// reached, so the test would otherwise pass vacuously).
	swaps int
	// deletes records the precondition carried by each delete, by object name.
	deletes map[string]*metav1.Preconditions
	// err records a failure inside the interceptor, where t.Fatalf is awkward.
	err error
}

func newReplacedObject(target types.NamespacedName, checkedUID types.UID) *replacedObject {
	return &replacedObject{
		target:         target,
		checkedUID:     checkedUID,
		replacementUID: types.UID("replacement-object-uid"),
		deletes:        map[string]*metav1.Preconditions{},
	}
}

func (ro *replacedObject) funcs() interceptor.Funcs {
	return interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if err := c.Get(ctx, key, obj, opts...); err != nil {
				return err
			}
			ro.swap(ctx, c, key, obj)
			return nil
		},
		Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			pre := (&client.DeleteOptions{}).ApplyOptions(opts).Preconditions
			ro.deletes[obj.GetName()] = pre
			// The API server's precondition check: the delete is refused while the
			// object about to be deleted is not the one the precondition names.
			current := obj.DeepCopyObject().(client.Object)
			if err := c.Get(ctx, client.ObjectKeyFromObject(obj), current); err != nil {
				return c.Delete(ctx, obj, opts...) // already gone: nothing left to bind to
			}
			if pre != nil && pre.UID != nil && *pre.UID != current.GetUID() {
				return apierrors.NewConflict(schema.GroupResource{Group: "test", Resource: "objects"}, obj.GetName(),
					fmt.Errorf("Precondition failed: UID in precondition: %v, UID in object meta: %v", *pre.UID, current.GetUID()))
			}
			return c.Delete(ctx, obj, opts...)
		},
	}
}

// swap replaces the object at key once, right after the Get that returned
// checkedUID: it is deleted and a different object is created under the same
// name. Anything the controller held from that Get now refers to an object that
// does not exist, and the name points at one no ownership check has seen.
func (ro *replacedObject) swap(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object) {
	if ro.err != nil || ro.swaps > 0 || key.Name != ro.target.Name || key.Namespace != ro.target.Namespace {
		return
	}
	if obj.GetUID() != ro.checkedUID {
		return // a different object already holds the name
	}
	if err := c.Delete(ctx, obj.DeepCopyObject().(client.Object)); err != nil {
		ro.err = fmt.Errorf("staging the replacement: deleting %s: %w", key, err)
		return
	}
	replacement := obj.DeepCopyObject().(client.Object)
	replacement.SetUID(ro.replacementUID)
	replacement.SetResourceVersion("")
	if err := c.Create(ctx, replacement); err != nil {
		ro.err = fmt.Errorf("staging the replacement: creating %s: %w", key, err)
		return
	}
	ro.swaps++
}

// TestDeleteRefusesAReplacedObject pins the check-then-use race in the two
// paths that verify an object's owner and delete it by name: bound to the
// checked UID, the delete spares a replacement and the caller re-reads.
func TestDeleteRefusesAReplacedObject(t *testing.T) {
	const checkedUID = types.UID("checked-object-uid")

	cases := []struct {
		name string
		// target is the object the path checks and deletes.
		target types.NamespacedName
		// empty returns a fresh, typed object for reading the target back.
		empty func() client.Object
		// seed returns the objects the path will find: the one at target carries
		// checkedUID and this instance's ownership.
		seed func(t *testing.T, scheme *runtime.Scheme) []client.Object
		// call runs the path under test.
		call func(t *testing.T, ctx context.Context, r *AgentInstanceReconciler) error
	}{
		{
			name:   "ensurePod drift deletion",
			target: types.NamespacedName{Namespace: testNamespace, Name: testPodName},
			empty:  func() client.Object { return &corev1.Pod{} },
			seed: func(t *testing.T, scheme *runtime.Scheme) []client.Object {
				spec := agentSpec()
				stale := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
				stale.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: "stale-rev"}
				stale.UID = checkedUID
				ownByTestInstance(t, scheme, stale)
				return []client.Object{stale}
			},
			call: func(t *testing.T, ctx context.Context, r *AgentInstanceReconciler) error {
				spec := agentSpec()
				desired := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
				desired.Annotations = map[string]string{k8s.KubeconfigRevisionAnnotation: "rotated-rev"}
				ownByTestInstance(t, r.Scheme, desired)
				recreate, err := r.ensurePod(ctx, desired)
				if recreate {
					t.Errorf("ensurePod reported recreate=true for a Pod it did not delete: the caller would wait out the short requeue for a deletion that never happened")
				}
				return err
			},
		},
		{
			name:   "deletePod failed-pod heal",
			target: types.NamespacedName{Namespace: testNamespace, Name: testPodName},
			empty:  func() client.Object { return &corev1.Pod{} },
			seed: func(t *testing.T, scheme *runtime.Scheme) []client.Object {
				spec := agentSpec()
				failed := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
				failed.Status.Phase = corev1.PodFailed
				failed.UID = checkedUID
				ownByTestInstance(t, scheme, failed)
				return []client.Object{failed}
			},
			call: func(t *testing.T, ctx context.Context, r *AgentInstanceReconciler) error {
				spec := agentSpec()
				desired := spec.PodFor(testPodName, testInstanceName, testPVCName, testPodName)
				ownByTestInstance(t, r.Scheme, desired)
				return r.deletePod(ctx, desired)
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			scheme := testScheme(t)
			race := newReplacedObject(tc.target, checkedUID)
			cl := interceptor.NewClient(testClientBuilder(scheme, tc.seed(t, scheme)...).Build(), race.funcs())
			r := &AgentInstanceReconciler{Client: cl, Scheme: scheme, Cfg: testAgentCfg()}

			err := tc.call(t, ctx, r)

			if race.err != nil {
				t.Fatalf("staging the race: %v", race.err)
			}
			if race.swaps != 1 {
				t.Fatalf("the object at %s was replaced %d time(s), want 1: the delete under test was never reached", tc.target, race.swaps)
			}
			// The delete is bound to the object that was checked: its UID is the
			// precondition.
			pre, ok := race.deletes[tc.target.Name]
			if !ok {
				t.Fatalf("no delete of %s was attempted", tc.target)
			}
			if pre == nil || pre.UID == nil || *pre.UID != checkedUID {
				t.Errorf("delete of %s carried precondition %+v, want UID %q (the object whose owner was checked)", tc.target, pre, checkedUID)
			}

			// The replacement is still there: nothing vetted it, so nothing may
			// delete it.
			got := tc.empty()
			got.SetName(tc.target.Name)
			got.SetNamespace(tc.target.Namespace)
			if err := cl.Get(ctx, client.ObjectKeyFromObject(got), got); err != nil {
				t.Fatalf("the object at %s is gone: %v -- the delete hit the replacement instead of the object that was checked", tc.target, err)
			}
			if got.GetUID() != race.replacementUID {
				t.Errorf("object at %s has uid %q, want the replacement %q", tc.target, got.GetUID(), race.replacementUID)
			}

			// Fail closed: the caller is told the object changed under it and
			// re-reads, rather than carrying the delete out.
			if err == nil {
				t.Errorf("the path swallowed a failed delete precondition; want the Conflict returned so the caller re-reads")
			} else if !apierrors.IsConflict(err) {
				t.Errorf("err = %v, want a Conflict from the failed precondition", err)
			}
		})
	}
}

// ---- watch mapping ----
//
// The controller watches AgentTemplates and Secrets. Both map functions must
// reconcile only the instances that actually depend on the object that changed:
// the earlier "any change re-reconciles every instance" mapping re-ran N
// reconciles for objects no instance reads (an unrelated Secret, another
// user's kubeconfig, a template nobody references).

// testInstanceNamed builds a namespaced instance. Unlike testInstance it sets
// metadata.namespace: the map functions list by namespace (Cfg.Namespace), so a
// namespace-less object would never be listed and the test would pass vacuously.
func testInstanceNamed(name, template, owner string) *v1alpha1.AgentInstance {
	return &v1alpha1.AgentInstance{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: testNamespace},
		Spec:       v1alpha1.AgentInstanceSpec{TemplateRef: template, Owner: owner},
	}
}

// testTemplateWithCredential builds a template whose single provider reads the
// credential Secret credentialName.
func testTemplateWithCredential(name, credentialName string) *v1alpha1.AgentTemplate {
	return &v1alpha1.AgentTemplate{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: testNamespace},
		Spec: v1alpha1.AgentTemplateSpec{
			Runtime: v1alpha1.RuntimeOpenClaw,
			Providers: []v1alpha1.TemplateProviderSpec{{
				Name:          "nvidia-proxy",
				Endpoint:      "https://integrate.api.nvidia.com/v1",
				Models:        []string{"meta/llama-3.1-8b-instruct"},
				CredentialRef: &corev1.LocalObjectReference{Name: credentialName},
			}},
		},
	}
}

// reqNames returns the sorted names of the mapped requests, so assertions do
// not depend on list ordering.
func reqNames(reqs []reconcile.Request) []string {
	names := make([]string, 0, len(reqs))
	for _, req := range reqs {
		names = append(names, req.Name)
	}
	sort.Strings(names)
	return names
}

// TestMapTemplateToInstancesMapsOnlyReferencingInstances verifies an
// AgentTemplate event reconciles the instances whose spec.templateRef names it,
// and leaves instances on other templates alone.
func TestMapTemplateToInstancesMapsOnlyReferencingInstances(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testTemplateWithCredential("other", "other-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
		testInstanceNamed("b-other", "other", "b"),
	)

	got := reqNames(r.mapTemplateToInstances(context.Background(), testTemplateWithCredential("cubepilot", "cubepilot-llm")))
	want := []string{"a-cubepilot"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("mapTemplateToInstances = %v, want %v -- a template change must reconcile only the instances referencing it", got, want)
	}
}

// TestMapSecretToInstancesPlatformKubeconfigMapsAllInstances verifies the shared
// platform kubeconfig maps to every instance: every reconcile reads it (its
// resourceVersion feeds the Pod's kubeconfig-revision fingerprint).
func TestMapSecretToInstancesPlatformKubeconfigMapsAllInstances(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
		testInstanceNamed("b-cubepilot", "cubepilot", "b"),
	)

	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: k8s.KubeconfigSecretName, Namespace: testNamespace}}
	got := reqNames(r.mapSecretToInstances(context.Background(), secret))
	want := []string{"a-cubepilot", "b-cubepilot"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("mapSecretToInstances(%s) = %v, want %v -- the platform kubeconfig is read by every reconcile", k8s.KubeconfigSecretName, got, want)
	}
}

// TestMapSecretToInstancesUserKubeconfigMapsOnlyItsOwner verifies a per-user
// kubeconfig Secret maps to that user's instances only.
func TestMapSecretToInstancesUserKubeconfigMapsOnlyItsOwner(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "zhang.wei"),
		testInstanceNamed("b-cubepilot", "cubepilot", "li.na"),
	)

	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: k8s.UserKubeconfigSecretFor("zhang.wei"), Namespace: testNamespace}}
	got := reqNames(r.mapSecretToInstances(context.Background(), secret))
	want := []string{"a-cubepilot"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("mapSecretToInstances(%s) = %v, want %v -- another user's kubeconfig is not read by this instance's reconcile",
			k8s.UserKubeconfigSecretFor("zhang.wei"), got, want)
	}
}

// TestMapSecretToInstancesCredentialMapsReferencingInstances verifies a model
// credential Secret maps to the instances whose template references it.
func TestMapSecretToInstancesCredentialMapsReferencingInstances(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testTemplateWithCredential("other", "other-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
		testInstanceNamed("b-other", "other", "b"),
	)

	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "cubepilot-llm", Namespace: testNamespace}}
	got := reqNames(r.mapSecretToInstances(context.Background(), secret))
	want := []string{"a-cubepilot"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("mapSecretToInstances(cubepilot-llm) = %v, want %v -- only the instance whose template references the credential reads it", got, want)
	}
}

// TestMapSecretToInstancesIgnoresUnrelatedSecret verifies a Secret no reconcile
// reads maps to nothing, instead of waking every instance in the namespace.
func TestMapSecretToInstancesIgnoresUnrelatedSecret(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
	)

	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "openclaw-config", Namespace: testNamespace}}
	if got := reqNames(r.mapSecretToInstances(context.Background(), secret)); len(got) != 0 {
		t.Errorf("mapSecretToInstances(openclaw-config) = %v, want none -- no reconcile reads that Secret", got)
	}
}

// TestMapSecretToInstancesIgnoresForeignScope verifies the mapper is inert for
// objects it does not own the mapping for: a Secret outside the platform
// namespace (the cache is namespace-scoped, this is the belt-and-braces guard)
// and a non-Secret object.
func TestMapSecretToInstancesIgnoresForeignScope(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
	)

	foreign := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: k8s.KubeconfigSecretName, Namespace: "kube-system"}}
	if got := reqNames(r.mapSecretToInstances(context.Background(), foreign)); len(got) != 0 {
		t.Errorf("mapSecretToInstances(secret in kube-system) = %v, want none", got)
	}

	if got := reqNames(r.mapSecretToInstances(context.Background(), testInstance())); len(got) != 0 {
		t.Errorf("mapSecretToInstances(non-Secret) = %v, want none", got)
	}
}

// TestMapTemplateToInstancesIgnoresForeignTemplate verifies a template outside
// the platform namespace is inert even when its name collides with one the
// instances reference. Reconcile resolves templates in the platform namespace
// only (templateFor), so a foreign template is not the object those instances
// read -- waking them for it is exactly the fan-out this mapping removes. The
// cache is namespace-scoped, so this is the belt-and-braces guard, mirroring
// the Secret mapper.
func TestMapTemplateToInstancesIgnoresForeignTemplate(t *testing.T) {
	r, _ := newTestReconciler(t,
		testTemplateWithCredential("cubepilot", "cubepilot-llm"),
		testInstanceNamed("a-cubepilot", "cubepilot", "a"),
	)

	foreign := testTemplateWithCredential("cubepilot", "cubepilot-llm")
	foreign.Namespace = "other"
	if got := reqNames(r.mapTemplateToInstances(context.Background(), foreign)); len(got) != 0 {
		t.Errorf("mapTemplateToInstances(template in namespace other) = %v, want none -- Reconcile never reads a template outside the platform namespace", got)
	}
}
