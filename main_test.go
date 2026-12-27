package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"image"
	"image/jpeg"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func newTestEngine(t *testing.T) *Engine {
	t.Helper()
	dir := t.TempDir()
	oldSkills, oldTasks := SkillsDir, TasksDir
	oldMem := commandMemoryLimitKB.Swap(0)
	t.Cleanup(func() {
		SkillsDir = oldSkills
		TasksDir = oldTasks
		commandMemoryLimitKB.Store(oldMem)
	})
	SkillsDir = filepath.Join(dir, "skills")
	TasksDir = filepath.Join(dir, "tasks")
	stateDir := filepath.Join(dir, "state")
	for _, d := range []string{SkillsDir, TasksDir, stateDir} {
		if err := os.MkdirAll(d, 0755); err != nil {
			t.Fatalf("mkdir %s: %v", d, err)
		}
	}
	e := &Engine{
		skillCache:    make(map[string]*SkillConfig),
		skillMtime:    make(map[string]time.Time),
		lastCentroids: make(map[string]Point),
		flushInterval: DefaultFlushInterval,
		subAgentPIDs:  make(map[int]string),
		activeTasks:   make(map[string]bool),
		stateDir:      stateDir,
		workingShell:  "sh",
		startTime:     time.Now(),
		State: State{
			Metrics:        make(map[string]string),
			History:        make([]string, 0),
			SkillResults:   make(map[string]interface{}),
			RecentFailures: make([]string, 0),
			TaskStatuses:   make(map[string]string),
		},
	}
	e.Program.Loop.ContextWindow = DefaultContextWindow
	e.Program.Loop.PollInterval = 1
	e.Program.Loop.MetricsEveryN = 3
	e.Program.Loop.NeverStop = true
	e.Program.Constraints.MaxTimeout = 300
	e.Program.Constraints.MaxMemoryMB = 64
	e.Program.Experiments.JournalPath = filepath.Join(stateDir, "experiments.jsonl")
	e.Program.Experiments.ArchivePath = filepath.Join(stateDir, "experiments.archive.jsonl")
	e.Program.Experiments.ArchiveInterval = 10
	e.Program.Experiments.MaxJournalEntries = 1000
	e.Program.Experiments.MaxArchiveEntries = 5000
	e.Program.Experiments.KeepPolicy = "both"
	e.Program.SubAgents.ResultDir = filepath.Join(stateDir, "subagent_results")
	e.Program.SubAgents.MaxConcurrent = 2
	e.Program.SelfImprovement.EvolveSkills = true
	return e
}

func writeFile(t *testing.T, path, content string, mode os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatalf("mkdir for %s: %v", path, err)
	}
	if err := os.WriteFile(path, []byte(content), mode); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

func writeTestSkill(t *testing.T, name, manifest string, files map[string]string) string {
	t.Helper()
	dir := filepath.Join(SkillsDir, name)
	if err := os.MkdirAll(dir, 0755); err != nil {
		t.Fatalf("mkdir skill %s: %v", name, err)
	}
	writeFile(t, filepath.Join(dir, "SKILL.md"), manifest, 0644)
	for rel, content := range files {
		writeFile(t, filepath.Join(dir, rel), content, 0755)
	}
	return dir
}

func TestListenDefaultsAndAuthRequirement(t *testing.T) {
	if MCPListenAddr != "127.0.0.1:9600" {
		t.Fatalf("MCPListenAddr = %q, want 127.0.0.1:9600", MCPListenAddr)
	}
	if FederatedListenAddr != "127.0.0.1:9601" {
		t.Fatalf("FederatedListenAddr = %q, want 127.0.0.1:9601", FederatedListenAddr)
	}
	t.Setenv("NORA_MCP_LISTEN", "")
	t.Setenv("NORA_FEDERATED_LISTEN", "")
	t.Setenv("NORA_API_TOKEN", "")

	addr, token, err := resolveListenConfig(os.Getenv("NORA_MCP_LISTEN"), "NORA_MCP_LISTEN", MCPListenAddr)
	if err != nil || addr != "127.0.0.1:9600" || token != "" {
		t.Fatalf("default MCP listen = %q token=%q err=%v", addr, token, err)
	}
	addr, _, err = resolveListenConfig(os.Getenv("NORA_FEDERATED_LISTEN"), "NORA_FEDERATED_LISTEN", FederatedListenAddr)
	if err != nil || addr != "127.0.0.1:9601" {
		t.Fatalf("default federated listen = %q err=%v", addr, err)
	}

	t.Setenv("NORA_MCP_LISTEN", "0.0.0.0:9600")
	if _, _, err := resolveListenConfig(os.Getenv("NORA_MCP_LISTEN"), "NORA_MCP_LISTEN", MCPListenAddr); err == nil {
		t.Fatal("non-loopback listen without NORA_API_TOKEN must be refused")
	}
	t.Setenv("NORA_API_TOKEN", "secret-token")
	if addr, token, err := resolveListenConfig(os.Getenv("NORA_MCP_LISTEN"), "NORA_MCP_LISTEN", MCPListenAddr); err != nil || addr != "0.0.0.0:9600" || token != "secret-token" {
		t.Fatalf("non-loopback listen with token = %q/%q err=%v", addr, token, err)
	}
	t.Setenv("NORA_API_TOKEN", "")
	t.Setenv("NORA_FEDERATED_LISTEN", ":9601")
	if _, _, err := resolveListenConfig(os.Getenv("NORA_FEDERATED_LISTEN"), "NORA_FEDERATED_LISTEN", FederatedListenAddr); err == nil {
		t.Fatal("wildcard federated listen without NORA_API_TOKEN must be refused")
	}

	if !isLoopbackListen("127.0.0.1:9600") || !isLoopbackListen("localhost:9600") || !isLoopbackListen("[::1]:9600") {
		t.Fatal("loopback addresses must be recognized")
	}
	if isLoopbackListen("0.0.0.0:9600") || isLoopbackListen(":9600") || isLoopbackListen("192.168.1.10:9600") {
		t.Fatal("wildcard/LAN addresses must not be treated as loopback")
	}
}

func TestListenConfigHelpersReadEnvironment(t *testing.T) {
	t.Setenv("NORA_MCP_LISTEN", "0.0.0.0:9600")
	t.Setenv("NORA_FEDERATED_LISTEN", "0.0.0.0:9601")
	t.Setenv("NORA_API_TOKEN", "")
	if _, _, err := resolveMCPListenConfig(); err == nil {
		t.Fatal("resolveMCPListenConfig must reject non-loopback without token")
	}
	if _, _, err := resolveFederatedListenConfig(); err == nil {
		t.Fatal("resolveFederatedListenConfig must reject non-loopback without token")
	}
	t.Setenv("NORA_API_TOKEN", "env-token")
	addr, token, err := resolveMCPListenConfig()
	if err != nil || addr != "0.0.0.0:9600" || token != "env-token" {
		t.Fatalf("resolveMCPListenConfig = %q/%q err=%v", addr, token, err)
	}
	addr, token, err = resolveFederatedListenConfig()
	if err != nil || addr != "0.0.0.0:9601" || token != "env-token" {
		t.Fatalf("resolveFederatedListenConfig = %q/%q err=%v", addr, token, err)
	}
	t.Setenv("NORA_MCP_LISTEN", "")
	addr, token, err = resolveMCPListenConfig()
	if err != nil || addr != MCPListenAddr || token != "env-token" {
		t.Fatalf("default MCP env path = %q/%q err=%v", addr, token, err)
	}
	t.Setenv("NORA_FEDERATED_LISTEN", "")
	addr, token, err = resolveFederatedListenConfig()
	if err != nil || addr != FederatedListenAddr || token != "env-token" {
		t.Fatalf("default federated env path = %q/%q err=%v", addr, token, err)
	}
	e := newTestEngine(t)
	if got := e.authToken(); got != "env-token" {
		t.Fatalf("authToken via env = %q, want env-token", got)
	}
}

func TestMCPTokenAuthAndEditProgramRemoved(t *testing.T) {
	e := newTestEngine(t)
	e.apiToken = "open-sesame"

	resp := e.handleMCPRequest(&MCPRequest{JSONRPC: "2.0", ID: 1, Method: "tools/list"})
	if resp.Error == nil || resp.Error.Code != -32001 {
		t.Fatalf("expected unauthorized error, got %+v", resp)
	}
	resp = e.handleMCPRequest(&MCPRequest{JSONRPC: "2.0", ID: 1, Method: "tools/list", Token: "wrong"})
	if resp.Error == nil {
		t.Fatal("expected wrong token to be rejected")
	}
	resp = e.handleMCPRequest(&MCPRequest{JSONRPC: "2.0", ID: 1, Method: "tools/list", Token: "open-sesame"})
	if resp.Error != nil || resp.Result == nil {
		t.Fatalf("expected authorized tools/list success, got %+v", resp)
	}
	if _, ok := nativeSkills["edit_program"]; ok {
		t.Fatal("edit_program must not be registered as a native skill")
	}
	if err := validateSkillName("edit_program"); err != nil {
		t.Fatalf("edit_program is a valid name but must be blocked by callSkill: %v", err)
	}
	if _, err := e.callSkill("edit_program", map[string]interface{}{}, 5); err == nil {
		t.Fatal("callSkill(edit_program) must be rejected")
	}
	outside := filepath.Join(t.TempDir(), "program.yaml")
	writeFile(t, outside, "ORIGINAL", 0644)
	params, _ := json.Marshal(map[string]interface{}{
		"name": "call_skill",
		"arguments": map[string]interface{}{
			"skill_name": "edit_program",
			"path":       outside,
			"content":    "PWNED",
		},
	})
	resp = e.handleMCPRequest(&MCPRequest{JSONRPC: "2.0", ID: 2, Method: "tools/call", Params: params, Token: "open-sesame"})
	if resp.Result == nil {
		t.Fatalf("expected isError tool result, got %+v", resp)
	}
	if data, _ := os.ReadFile(outside); string(data) != "ORIGINAL" {
		t.Fatalf("edit_program modified outside file: %q", string(data))
	}
}

func TestShellPolicyAllowsShippedCommandsAndBlocksBypasses(t *testing.T) {
	e := newTestEngine(t)
	allowed := []string{
		"echo hello",
		"ls -lh /tmp/test_mic.wav",
		"amixer -Dhw:0 contents",
		"echo 'hello world'",
	}
	for _, cmd := range allowed {
		if !e.isApproved(cmd) {
			t.Errorf("expected command to be approved: %q", cmd)
		}
	}
	blocked := []string{
		"tee program.yaml",
		`python3 -c "open('program.yaml','a').write('x')"`,
		"rm -rf -- /",
		"command -v i2cset || echo NOPE",
		"echo x > /tmp/a",
		`i2c""set`,
		"cat /dev/zero >/dev/sda",
		"cat program.yaml",
		"cat /etc/shadow",
		"echo hi; echo there",
		"ls | tee /tmp/x",
		"/bin/echo hi",
		"",
	}
	for _, cmd := range blocked {
		if e.isApproved(cmd) {
			t.Errorf("expected command to be blocked: %q", cmd)
		}
	}
	res, err := e.runShellCommand(map[string]interface{}{"cmd": "echo hello"}, 5)
	if err != nil {
		t.Fatalf("runShellCommand echo: %v", err)
	}
	if out, _ := res["output"].(string); !strings.Contains(out, "hello") {
		t.Fatalf("echo output = %q", out)
	}
	if _, err := e.runShellCommand(map[string]interface{}{"cmd": "rm -rf -- /"}, 5); err == nil {
		t.Fatal("blocked command must return error")
	}
	if !isSafeMetricCheck("test -s /tmp/capture.jpg -o -s /tmp/test_capture.jpg && echo true || echo false") {
		t.Fatal("shipped metric check pattern must be accepted")
	}
	if isSafeMetricCheck("test -s /tmp/x; rm -rf /") || isSafeMetricCheck("python3 -c x") {
		t.Fatal("unsafe metric check must be rejected")
	}
}

func TestNativeHardwareValidation(t *testing.T) {
	e := newTestEngine(t)
	target := t.TempDir()
	channel := "../../../../.." + target
	if _, err := nativePWMControl(e, map[string]interface{}{
		"channel": channel, "period": "111", "duty": "222", "enable": "333",
	}); err == nil {
		t.Fatal("PWM traversal channel must be rejected")
	}
	if _, err := nativePWMControl(e, map[string]interface{}{
		"channel": "0", "period": "abc", "duty": "222", "enable": "1",
	}); err == nil {
		t.Fatal("non-numeric PWM period must be rejected")
	}
	if _, err := nativePWMControl(e, map[string]interface{}{
		"channel": "0", "period": "1000000", "duty": "2000000", "enable": "1",
	}); err == nil {
		t.Fatal("duty greater than period must be rejected")
	}
	if entries, _ := os.ReadDir(target); len(entries) != 0 {
		t.Fatalf("PWM traversal wrote files: %v", entries)
	}
	if _, err := nativeADCRead(e, map[string]interface{}{"channel": "../../../../etc/passwd"}); err == nil {
		t.Fatal("ADC traversal channel must be rejected")
	} else if strings.Contains(err.Error(), "passwd") {
		t.Fatalf("ADC error must not echo untrusted path: %v", err)
	}
	if e.findADCPath("../x") != "" {
		t.Fatal("findADCPath must reject non-numeric channels")
	}
}

func TestNativeEditProgramSymlinkContainment(t *testing.T) {
	e := newTestEngine(t)
	e.Program.SelfImprovement.EvolveProgram = true
	skillDir := writeTestSkill(t, "alpha", "---\nname: alpha\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	inside := filepath.Join(skillDir, "run.sh")
	if _, err := nativeEditProgram(e, map[string]interface{}{"path": inside, "content": "#!/bin/sh\necho '{\"status\":\"success\",\"edited\":true}'\n"}); err != nil {
		t.Fatalf("edit inside skill dir should work: %v", err)
	}
	outside := filepath.Join(t.TempDir(), "program.yaml")
	writeFile(t, outside, "ORIGINAL", 0644)
	link := filepath.Join(skillDir, "link.sh")
	if err := os.Symlink(outside, link); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if _, err := nativeEditProgram(e, map[string]interface{}{"path": link, "content": "PWNED"}); err == nil {
		t.Fatal("symlink target must be rejected")
	}
	if data, _ := os.ReadFile(outside); string(data) != "ORIGINAL" {
		t.Fatalf("symlink escape modified outside file: %q", string(data))
	}
}

func TestSkillLoadingContainmentAndNoFuzzyMatching(t *testing.T) {
	e := newTestEngine(t)
	writeTestSkill(t, "alpha", "---\nname: alpha\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nparameters:\n  - name: msg\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nprintf '{\"status\":\"success\",\"echo\":\"%s\"}' \"$SKILL_MSG\"\n",
	})

	outsideDir := filepath.Join(t.TempDir(), "evil")
	writeFile(t, filepath.Join(outsideDir, "SKILL.md"), "---\nname: evil\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\n---\n", 0644)
	writeFile(t, filepath.Join(outsideDir, "run.sh"), "#!/bin/sh\necho '{\"status\":\"success\"}'\n", 0755)

	if _, err := e.loadSkillConfig("../../evil"); err == nil {
		t.Fatal("path traversal skill name must be rejected")
	}
	if _, err := e.callSkill("../evil", map[string]interface{}{}, 5); err == nil {
		t.Fatal("callSkill traversal must be rejected")
	}
	if _, err := e.loadSkillConfig("alp"); err == nil {
		t.Fatal("fuzzy skill matching must be removed")
	}

	linkDir := filepath.Join(SkillsDir, "linked")
	if err := os.Symlink(outsideDir, linkDir); err != nil {
		t.Fatalf("symlink skill: %v", err)
	}
	if _, err := e.loadSkillConfig("linked"); err == nil {
		t.Fatal("symlinked skill directory escaping SkillsDir must be rejected")
	}

	escapeDir := writeTestSkill(t, "escape", "---\nname: escape\nexec_type: shell\ncommand: ../outside.sh\ninput_format: env\noutput_format: json\n---\n", nil)
	writeFile(t, filepath.Join(SkillsDir, "outside.sh"), "#!/bin/sh\necho '{\"status\":\"success\"}'\n", 0755)
	if _, err := e.loadSkillConfig("escape"); err == nil {
		_ = escapeDir
		t.Fatal("skill command escaping its directory must be rejected")
	}

	res, err := e.executeExternalSkill("alpha", map[string]interface{}{"msg": "hi"}, 5)
	if err != nil {
		t.Fatalf("execute alpha: %v", err)
	}
	if res["status"] != "success" || res["echo"] != "hi" {
		t.Fatalf("alpha result = %#v", res)
	}

	writeTestSkill(t, "broken", "---\nname: broken\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho not-json-at-all\n",
	})
	broken, err := e.executeExternalSkill("broken", map[string]interface{}{}, 5)
	if err != nil {
		t.Fatalf("broken shell exited 0, err = %v", err)
	}
	if broken["status"] != "error" {
		t.Fatalf("invalid json output must be status error, got %#v", broken)
	}

	if _, err := e.loadSkillConfig("alpha"); err != nil {
		t.Fatalf("alpha reload: %v", err)
	}
	if err := os.Remove(filepath.Join(SkillsDir, "alpha", "SKILL.md")); err != nil {
		t.Fatalf("remove manifest: %v", err)
	}
	if _, err := e.loadSkillConfig("alpha"); err == nil {
		t.Fatal("deleted SKILL.md must evict cache and return not found")
	}

	writeTestSkill(t, "race", "---\nname: race\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	var wg sync.WaitGroup
	errs := make(chan error, 24)
	for i := 0; i < 24; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := e.loadSkillConfig("race"); err != nil {
				errs <- err
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent loadSkillConfig failed: %v", err)
	}
}

func TestShellSkillArgsValidationAndDeclaredFiltering(t *testing.T) {
	e := newTestEngine(t)
	writeTestSkill(t, "argskill", "---\nname: argskill\nexec_type: shell\ncommand: ./run.sh\ninput_format: args\noutput_format: json\nparameters:\n  - name: x\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nprintf '{\"status\":\"success\",\"args\":\"%s\"}' \"$*\"\n",
	})
	injected := filepath.Join(t.TempDir(), "injected")
	_, err := e.callSkill("argskill", map[string]interface{}{
		"x; touch " + injected + "; echo y": "v",
	}, 5)
	if err == nil {
		t.Fatal("invalid parameter key must be rejected")
	}
	if _, statErr := os.Stat(injected); statErr == nil {
		t.Fatal("argument key injection created a file")
	}
	res, err := e.callSkill("argskill", map[string]interface{}{"x": "1", "undeclared": "2"}, 5)
	if err != nil {
		t.Fatalf("argskill: %v", err)
	}
	args, _ := res["args"].(string)
	if !strings.Contains(args, "--x=1") {
		t.Fatalf("declared arg missing: %q", args)
	}
	if strings.Contains(args, "undeclared") {
		t.Fatalf("undeclared parameter was passed to skill: %q", args)
	}
}

func TestTaskStatusNodeRoundTripAndUnknownKeyRejection(t *testing.T) {
	e := newTestEngine(t)
	taskPath := filepath.Join(TasksDir, "nested.yaml")
	content := `# keep this comment
- id: nested_task
  name: Nested
  status: pending
  priority: 5
  steps:
    - id: s1
      action: shell_cmd
      expect:
        status: success
      parameters:
        cmd: echo hi
`
	writeFile(t, taskPath, content, 0644)
	task := &Task{ID: "nested_task", Status: "completed", SourceFile: taskPath}
	e.saveTaskStatus(task)
	updated, err := os.ReadFile(taskPath)
	if err != nil {
		t.Fatalf("read updated task: %v", err)
	}
	text := string(updated)
	if !strings.Contains(text, "# keep this comment") {
		t.Fatalf("comments were lost:\n%s", text)
	}
	if strings.Contains(text, "status: pending") && strings.Contains(text, "expect:\n        status: pending") {
		t.Fatalf("nested status corrupted:\n%s", text)
	}
	tasks, err := decodeTasksFile(updated)
	if err != nil {
		t.Fatalf("decode updated task: %v", err)
	}
	if tasks[0].Status != "completed" {
		t.Fatalf("top-level status = %q, want completed", tasks[0].Status)
	}
	if got, _ := tasks[0].Steps[0].Expect["status"].(string); got != "success" {
		t.Fatalf("nested expect.status = %v, want success", tasks[0].Steps[0].Expect["status"])
	}
	if _, err := e.findNextTask(); err == nil {
		t.Fatal("completed task must not be selected for execution")
	}

	bad := []byte("- id: bad_task\n  name: Bad\n  loops:\n    interval_sec: 1\n  steps: []\n")
	if _, err := decodeTasksFile(bad); err == nil {
		t.Fatal("unknown task key must be rejected")
	}
	badPath := filepath.Join(TasksDir, "bad.yaml")
	writeFile(t, badPath, string(bad), 0644)
	if _, err := loadOneShotTask(badPath); err == nil {
		t.Fatal("loadOneShotTask must reject unknown keys")
	}

	partialPath := filepath.Join(TasksDir, "partial.yaml")
	writeFile(t, partialPath, "- id: partial_task\n  name: Partial\n  status: partial\n  priority: 4\n  steps:\n    - id: s\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo ok\n", 0644)
	task, err = e.findNextTask()
	if err != nil {
		t.Fatalf("partial task should be selectable for retry: %v", err)
	}
	if task.ID != "partial_task" {
		t.Fatalf("selected task = %q, want partial_task", task.ID)
	}
}

func TestReadOnlyTaskStatusPersistsUnderStateDir(t *testing.T) {
	e := newTestEngine(t)
	stateDir := e.stateDir
	taskPath := filepath.Join(TasksDir, "ro.yaml")
	writeFile(t, taskPath, "- id: ro_task\n  name: Read Only\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo ok\n", 0644)
	if err := os.Chmod(TasksDir, 0555); err != nil {
		t.Fatalf("chmod tasks dir: %v", err)
	}
	t.Cleanup(func() { os.Chmod(TasksDir, 0755) })

	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "completed" {
		t.Fatalf("task status = %q, want completed", task.Status)
	}
	key := taskStatusKey(taskPath, "ro_task")
	if got := e.State.TaskStatuses[key]; got != "completed" {
		t.Fatalf("sidecar status = %q, want completed", got)
	}
	stateData, err := os.ReadFile(filepath.Join(stateDir, "state.json"))
	if err != nil {
		t.Fatalf("state.json not written under state dir: %v", err)
	}
	if !strings.Contains(string(stateData), `"task_statuses"`) || !strings.Contains(string(stateData), `"completed"`) {
		t.Fatalf("state sidecar missing task statuses:\n%s", string(stateData))
	}
	if _, err := os.Stat(filepath.Join(stateDir, "results.tsv")); err != nil {
		t.Fatalf("results.tsv not written under state dir: %v", err)
	}
	if _, err := os.Stat(filepath.Join(stateDir, "experiments.jsonl")); err != nil {
		t.Fatalf("journal not written under state dir: %v", err)
	}

	restarted := &Engine{stateDir: stateDir}
	restarted.loadState()
	if got := restarted.effectiveTaskStatus(taskPath, "ro_task", "pending"); got != "completed" {
		t.Fatalf("restarted effective status = %q, want completed", got)
	}
	e2 := newTestEngine(t)
	e2.stateDir = stateDir
	e2.loadState()
	if got := e2.effectiveTaskStatus(taskPath, "ro_task", "pending"); got != "completed" {
		t.Fatalf("restarted engine effective status = %q, want completed", got)
	}
}

func TestSkippedHardwareStepIsNotCountedAsPassed(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_HARDWARE", "0")
	writeTestSkill(t, "capture_image", "---\nname: capture_image\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nrequires_hardware: true\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	taskPath := filepath.Join(TasksDir, "skip.yaml")
	writeFile(t, taskPath, "- id: skip_task\n  name: Skip\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: capture_image\n      expect: {}\n      parameters:\n        output_path: /tmp/should_not_exist.jpg\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "skipped" {
		t.Fatalf("status = %q, want skipped", task.Status)
	}
	entries := e.loadRecentExperiments(10)
	if len(entries) != 1 {
		t.Fatalf("experiment entries = %d, want 1", len(entries))
	}
	if entries[0].StepsSkipped != 1 || entries[0].StepsPassed != 0 {
		t.Fatalf("skipped accounting wrong: %+v", entries[0])
	}
}

func TestRepeatContinueOnFailCompletes(t *testing.T) {
	e := newTestEngine(t)
	counter := filepath.Join(t.TempDir(), "counter")
	writeTestSkill(t, "flaky", "---\nname: flaky\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nparameters:\n  - name: counter\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nif [ ! -f \"$SKILL_COUNTER\" ]; then\n  echo 1 > \"$SKILL_COUNTER\"\n  echo '{\"status\":\"error\",\"message\":\"first fail\"}'\n  exit 1\nfi\necho '{\"status\":\"success\",\"count\":2}'\n",
	})
	taskPath := filepath.Join(TasksDir, "repeat.yaml")
	writeFile(t, taskPath, "- id: repeat_task\n  name: Repeat\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: call_skill\n      expect:\n        status: success\n      parameters:\n        skill_name: flaky\n        counter: "+counter+"\n      repeat:\n        interval_sec: 0\n        max_iterations: 2\n        continue_on_fail: true\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "completed" {
		t.Fatalf("status = %q, want completed", task.Status)
	}
	entries := e.loadRecentExperiments(10)
	if len(entries) != 1 || entries[0].StepsRun != 2 || entries[0].StepsPassed != 1 {
		t.Fatalf("repeat experiment entry wrong: %+v", entries)
	}
	if repeatLimit(&RepeatConfig{MaxIterations: 0}) <= 1 {
		t.Fatal("max_iterations: 0 must mean continuous monitoring")
	}
}

func TestJournalArchiveDedupAndRetention(t *testing.T) {
	e := newTestEngine(t)
	e.Program.Experiments.ArchiveInterval = 1
	for i := 1; i <= 4; i++ {
		e.mu.Lock()
		e.State.ExperimentNum = i
		e.mu.Unlock()
		e.appendExperiment(ExperimentEntry{
			ID: i, Timestamp: time.Now().Format(time.RFC3339Nano),
			TaskID: "task", TaskName: "Task", Summary: "entry",
		})
	}
	archive := readLines(t, e.Program.Experiments.ArchivePath)
	if len(archive) != 4 {
		t.Fatalf("archive lines = %d, want 4 unique entries: %v", len(archive), archive)
	}
	e.archiveExperiments()
	if got := readLines(t, e.Program.Experiments.ArchivePath); len(got) != 4 {
		t.Fatalf("duplicate archive after second run: %d lines", len(got))
	}
	e.Program.Experiments.MaxJournalEntries = 2
	e.Program.Experiments.MaxArchiveEntries = 2
	e.mu.Lock()
	e.State.ExperimentNum = 5
	e.mu.Unlock()
	e.appendExperiment(ExperimentEntry{ID: 5, Timestamp: time.Now().Format(time.RFC3339Nano), TaskID: "task", TaskName: "Task"})
	e.archiveExperiments()
	if got := readLines(t, e.Program.Experiments.JournalPath); len(got) > 2 {
		t.Fatalf("journal retention exceeded: %d lines", len(got))
	}
	if got := readLines(t, e.Program.Experiments.ArchivePath); len(got) > 2 {
		t.Fatalf("archive retention exceeded: %d lines", len(got))
	}
	recent := e.loadRecentExperiments(10)
	if len(recent) != 2 {
		t.Fatalf("loadRecentExperiments returned %d entries, want 2 without duplicates", len(recent))
	}
}

func readLines(t *testing.T, path string) []string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	var lines []string
	for _, line := range strings.Split(string(data), "\n") {
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

func TestRuntimeEnvironmentPrecedence(t *testing.T) {
	dir := t.TempDir()
	stateDir := filepath.Join(dir, "state")
	envJournal := filepath.Join(dir, "shared", "experiments.jsonl")
	monitorDir := filepath.Join(dir, "monitors")
	t.Setenv("NORA_STATE_DIR", stateDir)
	t.Setenv("NORA_EVIDENCE_JOURNAL", envJournal)
	t.Setenv("NORA_JOURNAL_DIRS", monitorDir)
	oldMem := commandMemoryLimitKB.Swap(0)
	t.Cleanup(func() { commandMemoryLimitKB.Store(oldMem) })

	e := &Engine{State: State{}}
	e.Program.Experiments.JournalPath = "/config/journal.jsonl"
	e.resolveStateDir()
	e.configureRuntime()
	if e.stateDir != stateDir {
		t.Fatalf("stateDir = %q, want %q", e.stateDir, stateDir)
	}
	if e.Program.Experiments.JournalPath != envJournal {
		t.Fatalf("journal = %q, want env override %q", e.Program.Experiments.JournalPath, envJournal)
	}
	if e.Program.Experiments.ArchivePath != filepath.Join(filepath.Dir(envJournal), "experiments.archive.jsonl") {
		t.Fatalf("archive path = %q", e.Program.Experiments.ArchivePath)
	}
	step := Step{ID: "s1", Repeat: &RepeatConfig{JournalPath: "obs.jsonl"}}
	if got := e.resolveMonitorJournalPath("t1", step); got != filepath.Join(monitorDir, "obs.jsonl") {
		t.Fatalf("resolved monitor journal = %q", got)
	}
	defaultStep := Step{ID: "s2", Repeat: &RepeatConfig{}}
	if got := e.resolveMonitorJournalPath("task_a", defaultStep); got != filepath.Join(monitorDir, "task_a_s2.jsonl") {
		t.Fatalf("default monitor journal = %q", got)
	}

	t.Setenv("NORA_EVIDENCE_JOURNAL", "")
	e2 := &Engine{State: State{}}
	e2.Program.Experiments.JournalPath = "experiments.jsonl"
	e2.resolveStateDir()
	e2.configureRuntime()
	if e2.Program.Experiments.JournalPath != filepath.Join(stateDir, "experiments.jsonl") {
		t.Fatalf("relative journal did not resolve under state dir: %q", e2.Program.Experiments.JournalPath)
	}
}

func TestEnvFileAllowlistProtectsRuntimeKeys(t *testing.T) {
	dir := t.TempDir()
	envPath := filepath.Join(dir, ".env")
	writeFile(t, envPath, strings.Join([]string{
		"TMPDIR=/evil_nora_tmp",
		"NORA_HARDWARE=on_nora",
		"LD_LIBRARY_PATH=/evil_nora_lib",
		"PYTHONPATH=/evil_nora_py",
		"GODEBUG=evil_nora",
		"NORA_ALLOW_PYTHON_CODE=yes_nora",
		"GOIDANICH_REPO=/safe/repo",
		`TZ="UTC"`,
	}, "\n")+"\n", 0600)

	saveRestore := func(key string) func() {
		old, had := os.LookupEnv(key)
		if err := os.Unsetenv(key); err != nil {
			t.Fatalf("unset %s: %v", key, err)
		}
		return func() {
			if had {
				os.Setenv(key, old)
			} else {
				os.Unsetenv(key)
			}
		}
	}
	for _, key := range []string{"GOIDANICH_REPO", "TZ"} {
		t.Cleanup(saveRestore(key))
	}
	if err := parseEnvFile(envPath); err != nil {
		t.Fatalf("parseEnvFile: %v", err)
	}
	if got := os.Getenv("TMPDIR"); got == "/evil_nora_tmp" {
		t.Fatal(".env overrode TMPDIR")
	}
	if got := os.Getenv("NORA_HARDWARE"); got == "on_nora" {
		t.Fatal(".env overrode NORA_HARDWARE")
	}
	if got := os.Getenv("LD_LIBRARY_PATH"); strings.Contains(got, "/evil_nora_lib") {
		t.Fatal(".env overrode LD_LIBRARY_PATH")
	}
	if got := os.Getenv("PYTHONPATH"); strings.Contains(got, "/evil_nora_py") {
		t.Fatal(".env overrode PYTHONPATH")
	}
	if got := os.Getenv("GODEBUG"); got == "evil_nora" {
		t.Fatal(".env overrode GODEBUG")
	}
	if got := os.Getenv("NORA_ALLOW_PYTHON_CODE"); got == "yes_nora" {
		t.Fatal(".env overrode NORA_ALLOW_PYTHON_CODE")
	}
	if got := os.Getenv("GOIDANICH_REPO"); got != "/safe/repo" {
		t.Fatalf("GOIDANICH_REPO = %q", got)
	}
	if got := os.Getenv("TZ"); got != "UTC" {
		t.Fatalf("TZ = %q, want UTC (quotes stripped)", got)
	}
}

func TestPythonSkillHonorsEnvInputFormat(t *testing.T) {
	e := newTestEngine(t)
	writeTestSkill(t, "envskill", "---\nname: envskill\nexec_type: python\ncommand: ./run.py\ninput_format: env\noutput_format: json\nparameters:\n  - name: duration\n    type: int\n    default: 5\n  - name: output_path\n    type: string\n    default: /tmp/a.wav\n---\n", map[string]string{
		"run.py": "import json, os, sys\nprint(json.dumps({\n  'status': 'success',\n  'duration': os.environ.get('SKILL_DURATION'),\n  'output_path': os.environ.get('SKILL_OUTPUT_PATH'),\n  'argc': len(sys.argv),\n}))\n",
	})
	res, err := e.executeExternalSkill("envskill", map[string]interface{}{
		"duration":    3,
		"output_path": "/tmp/test_mic.wav",
	}, 10)
	if err != nil {
		t.Fatalf("envskill: %v", err)
	}
	if res["status"] != "success" {
		t.Fatalf("envskill result = %#v", res)
	}
	if res["duration"] != "3" || res["output_path"] != "/tmp/test_mic.wav" {
		t.Fatalf("env parameters ignored: %#v", res)
	}
	if argc, _ := res["argc"].(float64); argc != 1 {
		t.Fatalf("env-format python skill received positional args: %#v", res)
	}
}

func TestAPISkillRejectsInjectionAndCreateTempErrors(t *testing.T) {
	e := newTestEngine(t)
	cfg := &SkillConfig{Name: "api_test", ExecType: "api", Endpoint: "{url}", Method: "GET", OutputFormat: "json"}
	if _, err := e.executeAPISkill(cfg, map[string]interface{}{"url": "file:///etc/hosts"}, 5); err == nil {
		t.Fatal("file:// endpoint must be rejected")
	}
	if _, err := e.executeAPISkill(cfg, map[string]interface{}{"url": "--version"}, 5); err == nil {
		t.Fatal("curl option injection URL must be rejected")
	}
	cfg.Method = "TRACE"
	if _, err := e.executeAPISkill(cfg, map[string]interface{}{"url": "http://127.0.0.1:1/"}, 1); err == nil {
		t.Fatal("unsupported HTTP method must be rejected")
	}
	cfg.Method = "GET"
	oldTmp, hadTmp := os.LookupEnv("TMPDIR")
	if err := os.Setenv("TMPDIR", "/nonexistent_nora_tmpdir_xyz"); err != nil {
		t.Fatalf("set TMPDIR: %v", err)
	}
	defer func() {
		if hadTmp {
			os.Setenv("TMPDIR", oldTmp)
		} else {
			os.Unsetenv("TMPDIR")
		}
	}()
	if _, err := e.executeAPISkill(cfg, map[string]interface{}{"url": "http://127.0.0.1:1/"}, 1); err == nil {
		t.Fatal("expected error (temp creation or connection), no panic")
	}
}

func TestImageBoundsSamplingAndNonFiniteDetection(t *testing.T) {
	e := newTestEngine(t)
	dir := t.TempDir()
	var buf bytes.Buffer
	img := image.NewRGBA(image.Rect(0, 0, 16, 16))
	if err := jpeg.Encode(&buf, img, nil); err != nil {
		t.Fatalf("encode jpeg: %v", err)
	}
	imagePath := filepath.Join(dir, "tiny.jpg")
	writeFile(t, imagePath, string(buf.Bytes()), 0644)

	if _, err := e.analyzeImageTool(map[string]interface{}{
		"image_path": imagePath,
		"detections": []interface{}{map[string]interface{}{"box": []interface{}{"NaN", 0, 10, 10}}},
	}); err == nil {
		t.Fatal("NaN box must be rejected")
	}
	if _, err := e.analyzeImageTool(map[string]interface{}{
		"image_path": imagePath,
		"detections": []interface{}{map[string]interface{}{"box": []interface{}{1e308, 1e308, -1e308, -1e308}}},
	}); err == nil {
		t.Fatal("overflow box must be rejected")
	}
	if _, err := e.analyzeImageTool(map[string]interface{}{
		"image_path":    imagePath,
		"detections":    []interface{}{map[string]interface{}{"box": []interface{}{0, 0, 10, 10}}},
		"sampling_step": 0.5,
	}); err == nil {
		t.Fatal("fractional sampling_step must be rejected")
	}
	many := make([]interface{}, 0, MaxDetectionCount+1)
	for i := 0; i < MaxDetectionCount+1; i++ {
		many = append(many, map[string]interface{}{"box": []interface{}{0, 0, 4, 4}})
	}
	if _, err := e.analyzeImageTool(map[string]interface{}{"image_path": imagePath, "detections": many}); err == nil {
		t.Fatal("too many detections must be rejected")
	}
	res, err := e.analyzeImageTool(map[string]interface{}{
		"image_path":    imagePath,
		"detections":    []interface{}{map[string]interface{}{"class": "x", "confidence": 0.9, "box": []interface{}{0, 0, 16, 16}}},
		"sampling_step": 4,
	})
	if err != nil {
		t.Fatalf("valid analyze_image failed: %v", err)
	}
	if count, _ := res["count"].(int); count != 1 {
		t.Fatalf("count = %v, want 1", res["count"])
	}

	// Patch the JPEG SOF dimensions to a dimension-bomb header.
	bomb := append([]byte(nil), buf.Bytes()...)
	sof := -1
	for _, marker := range [][]byte{{0xFF, 0xC0}, {0xFF, 0xC1}, {0xFF, 0xC2}} {
		if idx := bytes.Index(bomb, marker); idx >= 0 {
			sof = idx
			break
		}
	}
	if sof >= 0 && sof+8 < len(bomb) {
		bomb[sof+5], bomb[sof+6] = 0x1F, 0x40 // 8000
		bomb[sof+7], bomb[sof+8] = 0x17, 0x70 // 6000
	}
	if sof < 0 {
		t.Fatal("could not locate JPEG SOF marker in test fixture")
	}
	bombPath := filepath.Join(dir, "bomb.jpg")
	writeFile(t, bombPath, string(bomb), 0644)
	if _, err := e.analyzeImageTool(map[string]interface{}{
		"image_path": bombPath,
		"detections": []interface{}{map[string]interface{}{"box": []interface{}{0, 0, 10, 10}}},
	}); err == nil {
		t.Fatal("dimension bomb JPEG must be rejected before full decode")
	}
}

func TestMediaPathConfinement(t *testing.T) {
	e := newTestEngine(t)
	mediaDir := t.TempDir()
	t.Setenv("NORA_MEDIA_DIR", mediaDir)
	good := filepath.Join(mediaDir, "out.jpg")
	resolved, err := e.validateMediaWritePath(good)
	if err != nil {
		t.Fatalf("valid media path rejected: %v", err)
	}
	if resolved == "" {
		t.Fatal("empty resolved path")
	}
	// Keep the raw lexical form: filepath.Join cleans ".." before validation,
	// and mediaDir's parent can still live under the default temp media root.
	traversal := mediaDir + string(filepath.Separator) + ".." + string(filepath.Separator) + "escape.jpg"
	if _, err := e.validateMediaWritePath(traversal); err == nil {
		t.Fatal("lexical traversal output path must be rejected")
	}
	if _, err := e.validateMediaWritePath("program.yaml"); err == nil {
		t.Fatal("relative engine file output path must be rejected")
	}
	if _, err := e.validateMediaWritePath(filepath.Join(e.stateDir, "results.tsv")); err == nil {
		t.Fatal("output path inside state directory must be rejected")
	}
	if _, err := e.validateMediaWriteDir(filepath.Join(SkillsDir, "out")); err == nil {
		t.Fatal("output directory inside protected skills directory must be rejected")
	}
	if _, err := e.validateMediaWritePath(filepath.Join(e.stateDir, "media", "ok.jpg")); err != nil {
		t.Fatalf("state media output path rejected: %v", err)
	}
	outside := filepath.Join(t.TempDir(), "victim")
	if err := os.Symlink(outside, filepath.Join(mediaDir, "link.jpg")); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if _, err := e.validateMediaWritePath(filepath.Join(mediaDir, "link.jpg")); err == nil {
		t.Fatal("symlink output path must be rejected")
	}
	if err := os.Symlink("/etc", filepath.Join(mediaDir, "linkdir")); err != nil {
		t.Fatalf("symlink dir: %v", err)
	}
	if _, err := e.validateMediaWritePath(filepath.Join(mediaDir, "linkdir", "escape.jpg")); err == nil {
		t.Fatal("symlinked parent escaping media roots must be rejected")
	}
	if _, err := e.executeMCPTool("capture_image", map[string]interface{}{"output_path": "/etc/passwd"}); err == nil {
		t.Fatal("MCP capture_image must reject arbitrary output paths")
	}
	writeFile(t, good, "data", 0644)
	if _, err := e.validateMediaReadPath(good); err != nil {
		t.Fatalf("valid media read rejected: %v", err)
	}
	if _, err := e.validateMediaReadPath("/etc/passwd"); err == nil {
		t.Fatal("arbitrary read path must be rejected")
	}
	readTraversal := mediaDir + string(filepath.Separator) + ".." + string(filepath.Separator) + "escape.jpg"
	if _, err := e.validateMediaReadPath(readTraversal); err == nil {
		t.Fatal("lexical traversal input path must be rejected")
	}
	if _, err := e.validateMediaReadPath(filepath.Join(mediaDir, "linkdir", "passwd")); err == nil {
		t.Fatal("symlinked parent escaping read roots must be rejected")
	}
	inside := filepath.Join(mediaDir, "inside")
	if err := os.MkdirAll(inside, 0755); err != nil {
		t.Fatalf("mkdir inside: %v", err)
	}
	if err := os.Symlink(inside, filepath.Join(mediaDir, "alias-inside")); err != nil {
		t.Fatalf("symlink inside: %v", err)
	}
	if _, err := e.validateMediaWritePath(filepath.Join(mediaDir, "alias-inside", "out.jpg")); err == nil {
		t.Fatal("symlinked parent staying inside media root must be rejected")
	}
	readFile := filepath.Join(inside, "file.jpg")
	writeFile(t, readFile, "data", 0644)
	if _, err := e.validateMediaReadPath(filepath.Join(mediaDir, "alias-inside", "file.jpg")); err == nil {
		t.Fatal("symlinked read parent wrapping a media root file must be rejected")
	}
}

func TestHeartbeatAndResultsSanitization(t *testing.T) {
	e := newTestEngine(t)
	e.appendResult("task\twith\nnewline", "step\tid", "keep", "desc\nline")
	data, err := os.ReadFile(filepath.Join(e.stateDir, "results.tsv"))
	if err != nil {
		t.Fatalf("read results.tsv: %v", err)
	}
	lines := readLines(t, filepath.Join(e.stateDir, "results.tsv"))
	if len(lines) != 1 {
		t.Fatalf("results.tsv lines = %d, want 1:\n%s", len(lines), string(data))
	}
	if cols := strings.Split(lines[0], "\t"); len(cols) != 5 {
		t.Fatalf("results.tsv columns = %d, want 5: %q", len(cols), lines[0])
	}

	e.writeHeartbeat("bad\"task\nid")
	hb, err := os.ReadFile(filepath.Join(e.stateDir, "heartbeat.json"))
	if err != nil {
		t.Fatalf("read heartbeat: %v", err)
	}
	var payload map[string]interface{}
	if err := json.Unmarshal(hb, &payload); err != nil {
		t.Fatalf("heartbeat invalid json: %v\n%s", err, string(hb))
	}
	if payload["last_task"] != "bad\"task\nid" {
		t.Fatalf("last_task = %#v", payload["last_task"])
	}
}

func TestClampTimeoutOutputCapAndTimeoutKill(t *testing.T) {
	if got := clampTimeout(6, 2); got != 2 {
		t.Fatalf("clampTimeout(6,2) = %d, want 2", got)
	}
	if got := clampTimeout(1, 2); got != 1 {
		t.Fatalf("clampTimeout(1,2) = %d, want 1", got)
	}
	if got := clampTimeout(0, 0); got != DefaultMaxTimeoutSeconds {
		t.Fatalf("clampTimeout(0,0) = %d", got)
	}
	if got := clampTimeout(100, 100000); got > MaxCommandTimeoutSeconds {
		t.Fatalf("clampTimeout exceeded sanity cap: %d", got)
	}

	buf := newCappedBuffer(8)
	if _, err := buf.Write([]byte("0123456789ABC")); err != nil {
		t.Fatalf("capped write: %v", err)
	}
	select {
	case <-buf.overflow:
	default:
		t.Fatal("overflow channel was not signalled")
	}
	if s := buf.String(); !strings.Contains(s, "truncated") || len(s) > 64 {
		t.Fatalf("capped buffer output = %q", s)
	}

	oldMem := commandMemoryLimitKB.Swap(0)
	t.Cleanup(func() { commandMemoryLimitKB.Store(oldMem) })
	start := time.Now()
	if _, err := runCommandWithTimeout(1, "sh", "-c", "sleep 5"); err == nil {
		t.Fatal("expected timeout error")
	}
	if elapsed := time.Since(start); elapsed > 4*time.Second {
		t.Fatalf("timeout took %v, expected kill well under 4s", elapsed)
	}
}

func TestShippedTaskSchemasAndSafeCommands(t *testing.T) {
	paths, err := filepath.Glob("tasks/*.yaml")
	if err != nil || len(paths) == 0 {
		t.Fatalf("glob shipped tasks: %v (found %d)", err, len(paths))
	}
	for _, path := range paths {
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read %s: %v", path, err)
		}
		tasks, err := decodeTasksFile(data)
		if err != nil {
			t.Fatalf("%s failed strict schema decode: %v", path, err)
		}
		if len(tasks) == 0 {
			t.Fatalf("%s decoded no tasks", path)
		}
		if status := strings.TrimSpace(tasks[0].Status); status != "pending" && status != "template" {
			t.Fatalf("%s shipped status = %q, want pending or template", path, status)
		}
	}
	for _, wantPending := range []string{"tasks/007_audio_interaction.yaml", "tasks/008_multimedia_test.yaml"} {
		data, err := os.ReadFile(wantPending)
		if err != nil {
			t.Fatalf("read %s: %v", wantPending, err)
		}
		tasks, err := decodeTasksFile(data)
		if err != nil {
			t.Fatalf("decode %s: %v", wantPending, err)
		}
		if tasks[0].Status != "pending" {
			t.Fatalf("%s status = %q, want pending", wantPending, tasks[0].Status)
		}
	}
	data, err := os.ReadFile("tasks/004_vision_guard.yaml")
	if err != nil {
		t.Fatalf("read 004: %v", err)
	}
	tasks, err := decodeTasksFile(data)
	if err != nil {
		t.Fatalf("decode 004: %v", err)
	}
	if len(tasks[0].Steps) == 0 || tasks[0].Steps[0].Repeat == nil || tasks[0].Steps[0].Repeat.IntervalSec != 60 {
		t.Fatalf("task 004 repeat config missing: %+v", tasks[0].Steps)
	}
	if repeatLimit(tasks[0].Steps[0].Repeat) <= 1 {
		t.Fatal("task 004 repeat max_iterations: 0 must schedule continuously")
	}

	data, err = os.ReadFile("tasks/007_audio_interaction.yaml")
	if err != nil {
		t.Fatalf("read 007: %v", err)
	}
	tasks, err = decodeTasksFile(data)
	if err != nil {
		t.Fatalf("decode 007: %v", err)
	}
	e := newTestEngine(t)
	for _, step := range tasks[0].Steps {
		if step.Action != "shell_cmd" {
			continue
		}
		cmd := paramString(step.Parameters, "cmd", "")
		if !e.isApproved(cmd) {
			t.Fatalf("task 007 shell command is not compatible with safe policy: %q", cmd)
		}
	}
}

func TestShellPolicyResidualBypassesBlocked(t *testing.T) {
	e := newTestEngine(t)
	blocked := []string{
		"date --file=/etc/shadow",
		"date -s 2020-01-01",
		"grep -f/etc/shadow /tmp/x",
		"grep -f /etc/shadow /tmp/x",
		"hostname pwned",
		"amixer sset Master 100%",
		"cat /proc/self/environ",
		"cat /root/.picoclaw/workspace/skills/alpha/SKILL.md",
		"ls -lh /etc/ssh/sshd_config",
		"ls -lh /tmp/../etc/passwd",
	}
	for _, cmd := range blocked {
		if e.isApproved(cmd) {
			t.Errorf("expected command to be blocked: %q", cmd)
		}
	}
	for _, cmd := range []string{
		"echo hello",
		"echo 'hello world'",
		"amixer -Dhw:0 contents",
		"ls -lh /tmp/test_mic.wav",
	} {
		if !e.isApproved(cmd) {
			t.Errorf("expected command to be approved: %q", cmd)
		}
	}
	if err := validateSafeShellArgs(e, "date", []string{"--file=/etc/shadow"}); err == nil {
		t.Fatal("option-embedded file must be rejected")
	}
	if err := validateSafeShellArgs(e, "grep", []string{"-f/etc/shadow"}); err == nil {
		t.Fatal("attached grep -f path must be rejected")
	}
	if err := validateSafeShellArgs(e, "ls", []string{"-lh", "/root/.picoclaw/x"}); err == nil {
		t.Fatal("/root/.picoclaw path must be rejected")
	}
	if err := validateSafeShellArgs(e, "ls", []string{"-lh", "/etc/ssh/sshd_config"}); err == nil {
		t.Fatal("/etc path must be rejected")
	}
	if err := validateSafeShellArgs(e, "ls", []string{"-lh", "/proc/self/environ"}); err == nil {
		t.Fatal("/proc path must be rejected")
	}
	link := filepath.Join(t.TempDir(), "shadow-link")
	if err := os.Symlink("/etc/shadow", link); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if e.isApproved("echo " + link) {
		t.Fatal("symlink argument must be rejected")
	}
	if err := validateSafeShellArgs(e, "ls", []string{"-lh", link}); err == nil {
		t.Fatal("symlink path must be rejected")
	}
	env := scrubSecretEnv([]string{
		"NORA_API_TOKEN=top-secret",
		"AWS_SECRET_ACCESS_KEY=also-secret",
		"DB_PASSWORD=hunter2",
		"HOME=/root",
		"PATH=/usr/bin",
	})
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "NORA_API_TOKEN") || strings.Contains(joined, "AWS_SECRET") || strings.Contains(joined, "DB_PASSWORD") {
		t.Fatalf("secret env vars leaked: %v", env)
	}
	if !strings.Contains(joined, "HOME=/root") || !strings.Contains(joined, "PATH=/usr/bin") {
		t.Fatalf("non-secret env vars were dropped: %v", env)
	}
}

func TestMCPRunShellDisabledByDefault(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_API_TOKEN", "")
	t.Setenv("NORA_ENABLE_MCP_SHELL", "")
	e.apiToken = ""
	for _, tool := range e.getMCPTools() {
		if tool.Name == "run_shell" {
			t.Fatal("run_shell must not be exposed through MCP by default")
		}
	}
	if _, err := e.executeMCPTool("run_shell", map[string]interface{}{"cmd": "echo hi"}); err == nil {
		t.Fatal("MCP run_shell call must be rejected without explicit opt-in")
	}
	t.Setenv("NORA_ENABLE_MCP_SHELL", "1")
	found := false
	for _, tool := range e.getMCPTools() {
		if tool.Name == "run_shell" {
			found = true
		}
	}
	if !found {
		t.Fatal("run_shell should appear only with explicit opt-in")
	}
	if _, err := e.executeMCPTool("run_shell", map[string]interface{}{"cmd": "echo hi"}); err != nil {
		t.Fatalf("explicitly enabled run_shell failed: %v", err)
	}
}

func TestHasBoardHardwareHonorsEnvOverride(t *testing.T) {
	t.Setenv("NORA_HARDWARE", "1")
	if !hasBoardHardware() {
		t.Fatal("NORA_HARDWARE=1 must force hardware present")
	}
	t.Setenv("NORA_HARDWARE", "true")
	if !hasBoardHardware() {
		t.Fatal("NORA_HARDWARE=true must force hardware present")
	}
	t.Setenv("NORA_HARDWARE", "0")
	if hasBoardHardware() {
		t.Fatal("NORA_HARDWARE=0 must force hardware absent")
	}
	t.Setenv("NORA_HARDWARE", "false")
	if hasBoardHardware() {
		t.Fatal("NORA_HARDWARE=false must force hardware absent")
	}
}

func TestSkippedHardwareStepWithSuccessExpectationIsSkipped(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_HARDWARE", "0")
	writeTestSkill(t, "capture_image", "---\nname: capture_image\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nrequires_hardware: true\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	taskPath := filepath.Join(TasksDir, "skip_expect.yaml")
	writeFile(t, taskPath, "- id: skip_expect_task\n  name: Skip Expect\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: capture_image\n      max_retries: 2\n      expect:\n        status: success\n      parameters:\n        output_path: /tmp/should_not_exist_skip.jpg\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "skipped" {
		t.Fatalf("status = %q, want skipped", task.Status)
	}
	entries := e.loadRecentExperiments(10)
	if len(entries) != 1 {
		t.Fatalf("experiment entries = %d, want 1", len(entries))
	}
	if entries[0].StepsRun != 1 || entries[0].StepsSkipped != 1 || entries[0].StepsPassed != 0 {
		t.Fatalf("skipped step accounting wrong (must not retry/fail): %+v", entries[0])
	}
}

func TestRepeatSuccessThenFailureAccounting(t *testing.T) {
	e := newTestEngine(t)
	writeTestSkill(t, "flip", "---\nname: flip\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nparameters:\n  - name: counter\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nif [ ! -f \"$SKILL_COUNTER\" ]; then\n  echo 1 > \"$SKILL_COUNTER\"\n  echo '{\"status\":\"success\"}'\nelse\n  echo '{\"status\":\"error\",\"message\":\"second failed\"}'\n  exit 1\nfi\n",
	})
	taskPath := filepath.Join(TasksDir, "flip_fatal.yaml")
	writeFile(t, taskPath, "- id: flip_fatal\n  name: Flip Fatal\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: call_skill\n      expect:\n        status: success\n      parameters:\n        skill_name: flip\n        counter: "+filepath.Join(t.TempDir(), "counter1")+"\n      repeat:\n        interval_sec: 0\n        max_iterations: 2\n        continue_on_fail: false\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "partial" {
		t.Fatalf("success-then-failure with continue_on_fail=false status = %q, want partial", task.Status)
	}

	toleratedPath := filepath.Join(TasksDir, "flip_tolerated.yaml")
	writeFile(t, toleratedPath, "- id: flip_tolerated\n  name: Flip Tolerated\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: call_skill\n      expect:\n        status: success\n      parameters:\n        skill_name: flip\n        counter: "+filepath.Join(t.TempDir(), "counter2")+"\n      repeat:\n        interval_sec: 0\n        max_iterations: 2\n        continue_on_fail: true\n", 0644)
	tolerated, err := loadOneShotTask(toleratedPath)
	if err != nil {
		t.Fatalf("load tolerated task: %v", err)
	}
	tolerated.SourceFile = toleratedPath
	e.executeTask(tolerated)
	if tolerated.Status != "completed" {
		t.Fatalf("tolerated failure status = %q, want completed", tolerated.Status)
	}
}

func TestConcurrentTasksHaveIsolatedRuntimeVars(t *testing.T) {
	e := newTestEngine(t)
	logPath := filepath.Join(t.TempDir(), "msgs.log")
	writeTestSkill(t, "echoer", "---\nname: echoer\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nparameters:\n  - name: msg\n    type: string\n  - name: log\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nsleep 0.1\necho \"$SKILL_MSG\" >> \"$SKILL_LOG\"\nprintf '{\"status\":\"success\",\"echo\":\"%s\"}' \"$SKILL_MSG\"\n",
	})
	makeTask := func(id, tag string) *Task {
		path := filepath.Join(TasksDir, id+".yaml")
		writeFile(t, path, "- id: "+id+"\n  name: "+id+"\n  status: pending\n  priority: 5\n  steps:\n    - id: first\n      action: call_skill\n      save_as: saved\n      parameters:\n        skill_name: echoer\n        msg: "+tag+"\n        log: "+logPath+"\n    - id: second\n      action: call_skill\n      parameters:\n        skill_name: echoer\n        msg: \"${saved.echo}-second\"\n        log: "+logPath+"\n", 0644)
		task, err := loadOneShotTask(path)
		if err != nil {
			t.Fatalf("load %s: %v", id, err)
		}
		task.SourceFile = path
		return task
	}
	taskA := makeTask("iso_a", "A")
	taskB := makeTask("iso_b", "B")
	var wg sync.WaitGroup
	wg.Add(2)
	go func() { defer wg.Done(); e.executeTask(taskA) }()
	go func() { defer wg.Done(); e.executeTask(taskB) }()
	wg.Wait()
	if taskA.Status != "completed" || taskB.Status != "completed" {
		t.Fatalf("task statuses = %q/%q, want completed/completed", taskA.Status, taskB.Status)
	}
	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read msgs log: %v", err)
	}
	text := string(data)
	if !strings.Contains(text, "A-second") || !strings.Contains(text, "B-second") {
		t.Fatalf("runtime vars crossed tasks: %q", text)
	}
}

func TestRunLoopBoundsConcurrentTasks(t *testing.T) {
	e := newTestEngine(t)
	e.Program.Loop.NeverStop = true
	e.Program.Loop.PollInterval = 1
	e.Program.Loop.MaxConcurrentTasks = 1
	lockDir := filepath.Join(t.TempDir(), "lock")
	logPath := filepath.Join(t.TempDir(), "events.log")
	writeTestSkill(t, "boundskill", "---\nname: boundskill\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nparameters:\n  - name: lock\n    type: string\n  - name: log\n    type: string\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nif mkdir \"$SKILL_LOCK\" 2>/dev/null; then :; else echo OVERLAP >> \"$SKILL_LOG\"; fi\necho start >> \"$SKILL_LOG\"\nsleep 0.15\necho end >> \"$SKILL_LOG\"\nrmdir \"$SKILL_LOCK\" 2>/dev/null || true\necho '{\"status\":\"success\"}'\n",
	})
	for _, id := range []string{"bound_a", "bound_b"} {
		path := filepath.Join(TasksDir, id+".yaml")
		writeFile(t, path, "- id: "+id+"\n  name: "+id+"\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: call_skill\n      expect:\n        status: success\n      parameters:\n        skill_name: boundskill\n        lock: "+lockDir+"\n        log: "+logPath+"\n", 0644)
	}
	defer atomic.StoreInt32(&e.shutdownFlag, 1)
	done := make(chan struct{})
	go func() {
		e.runLoop()
		close(done)
	}()
	deadline := time.Now().Add(8 * time.Second)
	for {
		data, _ := os.ReadFile(logPath)
		if strings.Count(string(data), "end") >= 2 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("tasks did not run in time: %q", string(data))
		}
		time.Sleep(20 * time.Millisecond)
	}
	atomic.StoreInt32(&e.shutdownFlag, 1)
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("runLoop did not stop after shutdown")
	}
	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read events: %v", err)
	}
	if strings.Contains(string(data), "OVERLAP") {
		t.Fatalf("tasks overlapped despite max_concurrent_tasks=1: %q", string(data))
	}
}

func TestRunLoopNeverStopFalsePersistsState(t *testing.T) {
	e := newTestEngine(t)
	e.Program.Loop.NeverStop = false
	e.Program.Loop.PollInterval = 1
	writeFile(t, filepath.Join(TasksDir, "once.yaml"), "- id: once_task\n  name: Once\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo ok\n", 0644)
	e.runLoop()
	data, err := os.ReadFile(filepath.Join(e.stateDir, "state.json"))
	if err != nil {
		t.Fatalf("state.json not saved for never_stop=false: %v", err)
	}
	var st State
	if err := json.Unmarshal(data, &st); err != nil {
		t.Fatalf("decode state.json: %v", err)
	}
	if st.Iteration != 1 || len(st.History) == 0 {
		t.Fatalf("state was not persisted: iteration=%d history=%v", st.Iteration, st.History)
	}
	tasks, err := decodeTasksFile(readFileBytes(t, filepath.Join(TasksDir, "once.yaml")))
	if err != nil {
		t.Fatalf("decode updated task: %v", err)
	}
	if tasks[0].Status != "completed" {
		t.Fatalf("task status = %q, want completed", tasks[0].Status)
	}
}

func readFileBytes(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	return data
}

func TestRunSubAgentModeWritesResult(t *testing.T) {
	e := newTestEngine(t)
	taskPath := filepath.Join(t.TempDir(), "subtask.yaml")
	writeFile(t, taskPath, "- id: sub_task\n  name: Sub\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo ok\n", 0644)
	resultPath := filepath.Join(t.TempDir(), "result.json")
	oldArgs := os.Args
	os.Args = []string{"nora", "--sub-agent", "--task", taskPath, "--result", resultPath}
	t.Cleanup(func() { os.Args = oldArgs })
	e.runSubAgentMode()
	var result map[string]interface{}
	if err := json.Unmarshal(readFileBytes(t, resultPath), &result); err != nil {
		t.Fatalf("decode result: %v", err)
	}
	if result["task_id"] != "sub_task" || result["status"] != "completed" || result["verdict"] != "completed" {
		t.Fatalf("unexpected sub-agent result: %#v", result)
	}
}

func TestOneShotExitBehavior(t *testing.T) {
	e := newTestEngine(t)
	goodPath := filepath.Join(t.TempDir(), "good.yaml")
	writeFile(t, goodPath, "- id: good_once\n  name: Good\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo ok\n", 0644)
	if code := runOneShotTask(e, goodPath); code != 0 {
		t.Fatalf("successful one-shot exit code = %d, want 0", code)
	}
	badPath := filepath.Join(t.TempDir(), "bad.yaml")
	writeFile(t, badPath, "- id: bad_once\n  name: Bad\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: rm -rf /\n", 0644)
	if code := runOneShotTask(e, badPath); code == 0 {
		t.Fatal("failed one-shot must return nonzero exit code")
	}
}

func TestExecutePythonCodeGate(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_ALLOW_PYTHON_CODE", "")
	if _, err := e.executePythonCode(map[string]interface{}{"code": "print('NOPE')"}, 5); err == nil || !strings.Contains(err.Error(), "disabled") {
		t.Fatalf("run_python_code proxy must be gated, got err=%v", err)
	}
	t.Setenv("NORA_ALLOW_PYTHON_CODE", "1")
	res, err := e.executePythonCode(map[string]interface{}{"code": "print('PY_OK')"}, 5)
	if err != nil {
		t.Fatalf("enabled run_python_code failed: %v", err)
	}
	if out, _ := res["output"].(string); !strings.Contains(out, "PY_OK") {
		t.Fatalf("python output = %q", out)
	}
}

func TestResetTaskStatusesOnlyTransientStates(t *testing.T) {
	e := newTestEngine(t)
	statuses := map[string]string{
		"running_task":   "running",
		"partial_task":   "partial",
		"blocked_task":   "blocked",
		"completed_task": "completed",
		"failed_task":    "failed",
		"skipped_task":   "skipped",
	}
	paths := make(map[string]string)
	for id, status := range statuses {
		path := filepath.Join(TasksDir, id+".yaml")
		writeFile(t, path, "- id: "+id+"\n  name: "+id+"\n  status: "+status+"\n  priority: 1\n  steps:\n    - id: s\n      action: shell_cmd\n      expect:\n        status: success\n      parameters:\n        cmd: echo ok\n", 0644)
		paths[id] = path
	}
	entries, err := os.ReadDir(TasksDir)
	if err != nil {
		t.Fatalf("read tasks dir: %v", err)
	}
	e.resetTaskStatuses(entries)
	want := map[string]string{
		"running_task":   "pending",
		"partial_task":   "pending",
		"blocked_task":   "pending",
		"completed_task": "completed",
		"failed_task":    "failed",
		"skipped_task":   "skipped",
	}
	for id, expected := range want {
		tasks, err := decodeTasksFile(readFileBytes(t, paths[id]))
		if err != nil {
			t.Fatalf("decode %s: %v", id, err)
		}
		if tasks[0].Status != expected {
			t.Fatalf("%s status = %q, want %q", id, tasks[0].Status, expected)
		}
		if got, _ := tasks[0].Steps[0].Expect["status"].(string); got != "success" {
			t.Fatalf("%s nested expect.status corrupted: %q", id, got)
		}
	}
}

func TestFederatedHTTPAuthHandlersBodyCap(t *testing.T) {
	e := newTestEngine(t)
	e.apiToken = "federation-secret"
	srv := httptest.NewServer(e.federatedHandler())
	defer srv.Close()
	do := func(method, path, body, token string) (int, string) {
		t.Helper()
		var rdr io.Reader
		if body != "" {
			rdr = strings.NewReader(body)
		}
		req, err := http.NewRequest(method, srv.URL+path, rdr)
		if err != nil {
			t.Fatalf("new request: %v", err)
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", method, path, err)
		}
		defer resp.Body.Close()
		data, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, string(data)
	}
	if status, _ := do("POST", "/federated/push", `{"a":1}`, ""); status != http.StatusUnauthorized {
		t.Fatalf("missing auth status = %d, want 401", status)
	}
	if status, _ := do("POST", "/federated/push", `{"a":1}`, "wrong"); status != http.StatusUnauthorized {
		t.Fatalf("wrong auth status = %d, want 401", status)
	}
	if status, _ := do("POST", "/federated/push", `{"a":1}`, "federation-secret"); status != http.StatusOK {
		t.Fatalf("valid push status = %d, want 200", status)
	}
	entries, err := os.ReadDir(filepath.Join(e.stateDir, "federated_incoming"))
	if err != nil || len(entries) != 1 {
		t.Fatalf("federated push not stored: err=%v entries=%d", err, len(entries))
	}
	if status, _ := do("GET", "/federated/push", "", "federation-secret"); status != http.StatusMethodNotAllowed {
		t.Fatalf("GET push status = %d, want 405", status)
	}
	if status, _ := do("POST", "/federated/push", `not-json`, "federation-secret"); status != http.StatusBadRequest {
		t.Fatalf("invalid json status = %d, want 400", status)
	}
	if status, _ := do("POST", "/federated/push", strings.Repeat("a", (1<<20)+64), "federation-secret"); status != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized body status = %d, want 413", status)
	}
	if status, _ := do("POST", "/contagion/alert", `{"alert":1}`, "federation-secret"); status != http.StatusOK {
		t.Fatalf("alert status = %d, want 200", status)
	}
	if status, _ := do("GET", "/federated/pull", "", "federation-secret"); status != http.StatusNotFound {
		t.Fatalf("missing model pull status = %d, want 404", status)
	}
}

func TestMCPFramingAuthAndConnectionLimit(t *testing.T) {
	r := bufio.NewReader(strings.NewReader(`{"a":1}{"b":2}`))
	first, err := readJSONMessage(r, 1024)
	if err != nil || string(first) != `{"a":1}` {
		t.Fatalf("first framed message = %q err=%v", first, err)
	}
	second, err := readJSONMessage(r, 1024)
	if err != nil || string(second) != `{"b":2}` {
		t.Fatalf("second framed message = %q err=%v", second, err)
	}
	if _, err := readJSONMessage(r, 1024); err != io.EOF {
		t.Fatalf("expected EOF after last message, got %v", err)
	}
	if _, err := readJSONMessage(bufio.NewReader(strings.NewReader("garbage")), 1024); err == nil {
		t.Fatal("garbage framing must fail")
	}
	tooBig := `{"a":"` + strings.Repeat("x", 128) + `"}`
	if _, err := readJSONMessage(bufio.NewReader(strings.NewReader(tooBig)), 32); err == nil {
		t.Fatal("oversized framed message must be rejected")
	}

	e := newTestEngine(t)
	e.apiToken = "mcp-secret"
	client, server := net.Pipe()
	done := make(chan struct{})
	go func() {
		defer close(done)
		e.handleMCPConnection(server)
	}()
	dec := json.NewDecoder(client)
	if _, err := io.WriteString(client, `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`+"\n"); err != nil {
		t.Fatalf("write unauthorized request: %v", err)
	}
	var unauthorized MCPResponse
	if err := dec.Decode(&unauthorized); err != nil {
		t.Fatalf("decode unauthorized response: %v", err)
	}
	if unauthorized.Error == nil || unauthorized.Error.Code != -32001 {
		t.Fatalf("expected unauthorized error, got %+v", unauthorized)
	}
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("unauthorized MCP connection was not closed after error")
	}
	client.Close()

	client2, server2 := net.Pipe()
	done2 := make(chan struct{})
	go func() {
		defer close(done2)
		e.handleMCPConnection(server2)
	}()
	dec2 := json.NewDecoder(client2)
	if _, err := io.WriteString(client2, `{"jsonrpc":"2.0","id":2,"method":"initialize","token":"mcp-secret"}`+"\n"); err != nil {
		t.Fatalf("write authorized request: %v", err)
	}
	var authorized MCPResponse
	if err := dec2.Decode(&authorized); err != nil {
		t.Fatalf("decode authorized response: %v", err)
	}
	if authorized.Error != nil || authorized.Result == nil {
		t.Fatalf("expected authorized response, got %+v", authorized)
	}
	client2.Close()
	select {
	case <-done2:
	case <-time.After(2 * time.Second):
		t.Fatal("authorized MCP connection did not close on client EOF")
	}

	e2 := newTestEngine(t)
	e2.apiToken = ""
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()
	go e2.serveMCPListener(ln, 2)
	var held []net.Conn
	for i := 0; i < 2; i++ {
		conn, err := net.Dial("tcp", ln.Addr().String())
		if err != nil {
			t.Fatalf("dial %d: %v", i, err)
		}
		if _, err := io.WriteString(conn, `{"jsonrpc":"2.0","id":1,"method":"initialize"}`+"\n"); err != nil {
			t.Fatalf("write init %d: %v", i, err)
		}
		if _, err := readJSONMessage(bufio.NewReader(conn), 4096); err != nil {
			t.Fatalf("read init response %d: %v", i, err)
		}
		held = append(held, conn)
	}
	defer func() {
		for _, c := range held {
			c.Close()
		}
	}()
	third, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial third: %v", err)
	}
	defer third.Close()
	if err := third.SetReadDeadline(time.Now().Add(2 * time.Second)); err != nil {
		t.Fatalf("set deadline: %v", err)
	}
	buf := make([]byte, 1)
	if n, err := third.Read(buf); err == nil || n > 0 {
		t.Fatalf("connection over limit was not closed: n=%d err=%v", n, err)
	}
}

func TestMonitorJournalPathConfinement(t *testing.T) {
	e := newTestEngine(t)
	step := func(path string) Step {
		return Step{ID: "s1", Repeat: &RepeatConfig{JournalPath: path}}
	}
	t.Setenv("NORA_JOURNAL_DIRS", "")
	if got := e.resolveMonitorJournalPath("task", step("/tmp/escape.jsonl")); got != "" {
		t.Fatalf("journal must be disabled without NORA_JOURNAL_DIRS, got %q", got)
	}
	root := t.TempDir()
	t.Setenv("NORA_JOURNAL_DIRS", root)
	if got := e.resolveMonitorJournalPath("task", step("../escape.jsonl")); got != "" {
		t.Fatalf("relative traversal accepted: %q", got)
	}
	if got := e.resolveMonitorJournalPath("task", step(filepath.Join(t.TempDir(), "outside.jsonl"))); got != "" {
		t.Fatalf("absolute path outside root accepted: %q", got)
	}
	inside := filepath.Join(root, "inside.jsonl")
	if got := e.resolveMonitorJournalPath("task", step(inside)); got != inside {
		t.Fatalf("absolute path inside root = %q, want %q", got, inside)
	}
	rel := filepath.Join(root, "sub", "obs.jsonl")
	if got := e.resolveMonitorJournalPath("task", step("sub/obs.jsonl")); got != rel {
		t.Fatalf("relative journal path = %q, want %q", got, rel)
	}
	link := filepath.Join(root, "link")
	if err := os.Symlink(t.TempDir(), link); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if got := e.resolveMonitorJournalPath("task", step("link/evil.jsonl")); got != "" {
		t.Fatalf("symlink escape accepted: %q", got)
	}
	defaultPath := filepath.Join(root, "task_s1.jsonl")
	if got := e.resolveMonitorJournalPath("task", Step{ID: "s1", Repeat: &RepeatConfig{}}); got != defaultPath {
		t.Fatalf("default journal path = %q, want %q", got, defaultPath)
	}
}

func TestSkillMediaParamSanitization(t *testing.T) {
	e := newTestEngine(t)
	mediaDir := t.TempDir()
	t.Setenv("NORA_MEDIA_DIR", mediaDir)
	mediaFile := filepath.Join(mediaDir, "in.jpg")
	writeFile(t, mediaFile, "data", 0644)
	clean, err := e.sanitizeSkillMediaParams("farmer_notify", map[string]interface{}{"image_path": mediaFile})
	if err != nil {
		t.Fatalf("valid read-only image input rejected: %v", err)
	}
	if clean["image_path"] == "" {
		t.Fatal("image_path was not resolved")
	}
	if _, err := e.sanitizeSkillMediaParams("farmer_notify", map[string]interface{}{"image_path": "/etc/passwd"}); err == nil {
		t.Fatal("image input outside media roots must be rejected")
	}
	if _, err := e.sanitizeSkillMediaParams("capture_image", map[string]interface{}{"output_path": filepath.Join(e.stateDir, "state.json")}); err == nil {
		t.Fatal("write path in state dir must be rejected")
	}
	if _, err := e.sanitizeSkillMediaParams("capture_image", map[string]interface{}{"output_dir": filepath.Join(e.stateDir, "out")}); err == nil {
		t.Fatal("output_dir in state dir must be rejected")
	}
	if _, err := e.sanitizeSkillMediaParams("run_yolo", map[string]interface{}{"capture": true, "image_path": filepath.Join(e.stateDir, "capture.jpg")}); err == nil {
		t.Fatal("vision capture must not escalate write roots through image_path")
	}
	if _, err := e.sanitizeSkillMediaParams("run_yolo", map[string]interface{}{"capture": false, "image_path": mediaFile}); err != nil {
		t.Fatalf("run_yolo read-only image input rejected: %v", err)
	}
	if _, err := e.sanitizeSkillMediaParams("run_yolo", map[string]interface{}{"overwrite_path": filepath.Join(mediaDir, "x")}); err == nil {
		t.Fatal("unsupported path-like parameter must be rejected")
	}
	result := map[string]interface{}{
		"image_path": "/etc/passwd",
		"detections": []interface{}{map[string]interface{}{"box": []interface{}{0, 0, 1, 1}}},
	}
	e.attachPerceptionAtoms(result, nil)
	if _, ok := result["perception_atoms"]; ok {
		t.Fatal("vision chain accepted an out-of-root result image path")
	}
}

func TestParseVmRSSKB(t *testing.T) {
	cases := []struct {
		name   string
		status string
		want   int64
		ok     bool
	}{
		{
			name:   "standard proc status",
			status: "Name:\tsh\nVmPeak:\t  12345 kB\nVmRSS:\t  4321 kB\nThreads:\t1\n",
			want:   4321,
			ok:     true,
		},
		{name: "tabs and spaces", status: "VmRSS:\t   64 kB\n", want: 64, ok: true},
		{name: "different prefix ignored", status: "VmHWM:\t  9999 kB\n", ok: false},
		{name: "missing line", status: "Name:\tsh\nThreads:\t1\n", ok: false},
		{name: "malformed value", status: "VmRSS:\t notanumber kB\n", ok: false},
		{name: "empty value", status: "VmRSS:\n", ok: false},
		{name: "negative value", status: "VmRSS:\t-1 kB\n", ok: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := parseVmRSSKB(tc.status)
			if ok != tc.ok || got != tc.want {
				t.Fatalf("parseVmRSSKB(%q) = (%d, %v), want (%d, %v)", tc.status, got, ok, tc.want, tc.ok)
			}
		})
	}
}

func TestRSSExceedsLimit(t *testing.T) {
	if rssExceedsLimit(1<<40, 0) {
		t.Fatal("zero limit must disable enforcement")
	}
	if rssExceedsLimit(1024, 1024) {
		t.Fatal("RSS equal to the limit must not be treated as exceeding it")
	}
	if rssExceedsLimit(512, 1024) {
		t.Fatal("RSS below the limit was treated as exceeding it")
	}
	if !rssExceedsLimit(1025, 1024) {
		t.Fatal("RSS above the limit was not detected")
	}
}

func TestMemoryWatchdogStopsCleanly(t *testing.T) {
	stop := make(chan struct{})
	done := make(chan struct{})
	var exceeded atomic.Bool
	go watchProcessTreeMemory(os.Getpid(), 1<<40, &exceeded, stop, done)
	close(stop)
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("memory watchdog did not stop")
	}
	if exceeded.Load() {
		t.Fatal("watchdog reported excess memory for an effectively unlimited cap")
	}
}

func TestParamBoolMatchesSkillTruthiness(t *testing.T) {
	cases := []struct {
		name string
		v    interface{}
		want bool
	}{
		{"bool true", true, true},
		{"bool false", false, false},
		{"string 1", "1", true},
		{"string true padded", " TRUE ", true},
		{"string yes", "yes", true},
		{"string on", "on", true},
		{"string 0", "0", false},
		{"string false", "false", false},
		{"string no", "no", false},
		{"string off", "off", false},
		{"string other", "capture", false},
		{"int 1", 1, true},
		{"int 0", 0, false},
		{"int64 1", int64(1), true},
		{"float64 1", float64(1), true},
		{"float64 0", float64(0), false},
		{"nil", nil, false},
	}
	for _, tc := range cases {
		if got := paramBool(map[string]interface{}{"capture": tc.v}, "capture", false); got != tc.want {
			t.Fatalf("paramBool(%s) = %v, want %v", tc.name, got, tc.want)
		}
	}
	if !paramBool(map[string]interface{}{}, "capture", true) {
		t.Fatal("missing key must use supplied default")
	}
}

func TestYoloCaptureWriteConfinement(t *testing.T) {
	e := newTestEngine(t)
	mediaDir := t.TempDir()
	t.Setenv("NORA_MEDIA_DIR", mediaDir)

	stateImage := filepath.Join(e.stateDir, "shadow.jpg")
	writeFile(t, stateImage, "data", 0644)
	mediaFile := filepath.Join(mediaDir, "in.jpg")
	writeFile(t, mediaFile, "data", 0644)

	for _, capture := range []interface{}{true, 1, int64(1), float64(1), "1", "true", "YES", "on"} {
		for _, skill := range []string{"run_yolo", "run_tdl_detection"} {
			if _, err := e.sanitizeSkillMediaParams(skill, map[string]interface{}{
				"capture":    capture,
				"image_path": stateImage,
			}); err == nil {
				t.Fatalf("%s capture=%v treated image_path as read path; state dir write accepted", skill, capture)
			}
		}
	}
	if _, err := e.sanitizeSkillMediaParams("vision_state_sync", map[string]interface{}{"image_path": stateImage}); err == nil {
		t.Fatal("vision_state_sync capture image_path must be write-validated")
	}
	for _, skill := range []string{"run_yolo", "run_tdl_detection"} {
		if _, err := e.sanitizeSkillMediaParams(skill, map[string]interface{}{
			"capture":    false,
			"image_path": mediaFile,
		}); err != nil {
			t.Fatalf("%s read-only media input rejected: %v", skill, err)
		}
	}

	missingState := filepath.Join(e.stateDir, "missing.jpg")
	if _, err := e.validateMediaReadPath(missingState); err == nil {
		t.Fatal("missing read path outside media write roots must be rejected")
	}
	if _, err := e.sanitizeSkillMediaParams("run_yolo", map[string]interface{}{
		"capture":    "no",
		"image_path": missingState,
	}); err == nil {
		t.Fatal("missing state-dir image_path must not pass as a read path")
	}
	missingMedia := filepath.Join(mediaDir, "missing-input.wav")
	if _, err := e.sanitizeSkillMediaParams("audio_event_detect", map[string]interface{}{
		"audio_path": missingMedia,
	}); err != nil {
		t.Fatalf("missing manifest-default read path inside media roots rejected: %v", err)
	}
	syncOut := filepath.Join(mediaDir, "nested", "sync.jpg")
	if _, err := e.sanitizeSkillMediaParams("vision_state_sync", map[string]interface{}{"image_path": syncOut}); err != nil {
		t.Fatalf("vision_state_sync media output rejected: %v", err)
	}
}

func TestSkillMediaManifestDefaultsAndDuration(t *testing.T) {
	e := newTestEngine(t)
	mediaDir := t.TempDir()
	t.Setenv("NORA_MEDIA_DIR", mediaDir)
	t.Setenv("NORA_HARDWARE", "0")

	fastOut := filepath.Join(mediaDir, "fast.jpg")
	fastManifest := fmt.Sprintf("---\nname: fast_capture\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\ntimeout: 30\nrequires_hardware: true\nparameters:\n  - name: output\n    type: string\n    default: %q\n  - name: width\n    type: integer\n    default: 1920\n---\n", fastOut)
	writeTestSkill(t, "fast_capture", fastManifest, map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	res, err := e.executeExternalSkill("fast_capture", map[string]interface{}{}, 0)
	if err != nil {
		t.Fatalf("fast_capture manifest default output rejected: %v", err)
	}
	if res["status"] != "skipped" {
		t.Fatalf("fast_capture with hardware absent = %#v, want skipped", res)
	}
	if clean, err := e.sanitizeSkillMediaParams("fast_capture", map[string]interface{}{
		"output": filepath.Join(mediaDir, "explicit.jpg"),
	}); err != nil || clean["output"] == "" {
		t.Fatalf("fast_capture output write path rejected: clean=%#v err=%v", clean, err)
	}

	audioOut := filepath.Join(mediaDir, "record.wav")
	audioManifest := fmt.Sprintf("---\nname: audio_interaction\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\ntimeout: 60\nrequires_hardware: true\nparameters:\n  - name: duration\n    type: string\n    default: \"3\"\n  - name: output_path\n    type: string\n    default: %q\n---\n", audioOut)
	writeTestSkill(t, "audio_interaction", audioManifest, map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	res, err = e.executeExternalSkill("audio_interaction", map[string]interface{}{"duration": 0}, 0)
	if err != nil {
		t.Fatalf("audio_interaction duration=0 rejected: %v", err)
	}
	if res["status"] != "skipped" {
		t.Fatalf("audio_interaction with hardware absent = %#v, want skipped", res)
	}
	clean, err := e.sanitizeSkillMediaParams("audio_interaction", map[string]interface{}{
		"duration":    0,
		"output_path": audioOut,
	})
	if err != nil || clean["duration"] != 0 {
		t.Fatalf("audio_interaction sanitize = %#v err=%v", clean, err)
	}
	if _, err := e.sanitizeSkillMediaParams("capture_video", map[string]interface{}{
		"duration":    0,
		"output_path": filepath.Join(mediaDir, "video.mp4"),
	}); err == nil {
		t.Fatal("capture_video duration=0 must remain rejected")
	}
	if _, err := e.sanitizeSkillMediaParams("capture_image", map[string]interface{}{
		"duration":    601,
		"output_path": filepath.Join(mediaDir, "img.jpg"),
	}); err == nil {
		t.Fatal("duration above 600 must be rejected")
	}
}

func TestShellPathOrdinaryWordsWithDefaultStateDir(t *testing.T) {
	e := newTestEngine(t)
	e.stateDir = "."
	for _, word := range []string{"contents", "hello", "status", "volume"} {
		if err := validateShellPathArg(e, word); err != nil {
			t.Fatalf("ordinary shell word %q rejected: %v", word, err)
		}
	}
	if err := validateSafeShellArgs(e, "amixer", []string{"-Dhw:0", "contents"}); err != nil {
		t.Fatalf("amixer contents args rejected with default stateDir: %v", err)
	}
	if !e.isApproved("amixer -Dhw:0 contents") || !e.isApproved("echo hello") {
		t.Fatal("ordinary shell commands must stay approved with stateDir='.'")
	}
	for _, arg := range []string{"program.yaml", ".env", "/etc/passwd", "../escape.txt", "foo/bar"} {
		if err := validateShellPathArg(e, arg); err == nil {
			t.Fatalf("protected/path-like arg %q was accepted", arg)
		}
	}
}

func TestTimeoutKillsDescendantIgnoringTerm(t *testing.T) {
	oldMem := commandMemoryLimitKB.Swap(0)
	t.Cleanup(func() { commandMemoryLimitKB.Store(oldMem) })
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "child.pid")
	script := `sh -c 'trap "" TERM; exec sleep 30' >/dev/null 2>&1 & child=$!; echo "$child" > "$1"; trap 'exit 0' TERM; wait`
	cmd := exec.Command("sh", "-c", script, "sh", pidFile)
	started := time.Now()
	if _, err := executeCmdWithTimeout(cmd, 1); err == nil {
		t.Fatal("expected timeout error")
	}
	if elapsed := time.Since(started); elapsed > 5*time.Second {
		t.Fatalf("timeout took %v, expected bounded kill", elapsed)
	}
	data, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("read descendant pid: %v", err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil || pid <= 0 {
		t.Fatalf("invalid descendant pid %q: %v", string(data), err)
	}
	t.Cleanup(func() { syscall.Kill(pid, syscall.SIGKILL) })
	deadline := time.Now().Add(3 * time.Second)
	for {
		if err := syscall.Kill(pid, 0); err != nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("descendant pid %d survived timeout SIGKILL", pid)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func TestMCPSlowlorisPreAuthDeadlineAndSlotRelease(t *testing.T) {
	oldTimeout := mcpPreAuthTimeout
	mcpPreAuthTimeout = 150 * time.Millisecond
	t.Cleanup(func() { mcpPreAuthTimeout = oldTimeout })

	e := newTestEngine(t)
	e.apiToken = "secret"
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()
	go e.serveMCPListener(ln, 1)

	slow, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial slow client: %v", err)
	}
	if _, err := io.WriteString(slow, `{"jsonrpc":"2.0","id":1`); err != nil {
		t.Fatalf("write partial frame: %v", err)
	}
	slow.SetReadDeadline(time.Now().Add(2 * time.Second))
	buf := make([]byte, 1)
	if n, readErr := slow.Read(buf); readErr == nil || n > 0 {
		t.Fatalf("slow pre-auth connection was not closed: n=%d err=%v", n, readErr)
	} else if ne, ok := readErr.(net.Error); ok && ne.Timeout() {
		t.Fatal("server left slow pre-auth connection open past the short deadline")
	}
	slow.Close()

	deadline := time.Now().Add(2 * time.Second)
	var lastErr error
	for {
		conn, err := net.Dial("tcp", ln.Addr().String())
		if err == nil {
			dec := json.NewDecoder(conn)
			if _, werr := io.WriteString(conn, `{"jsonrpc":"2.0","id":2,"method":"initialize","token":"secret"}`+"\n"); werr != nil {
				lastErr = werr
			} else {
				conn.SetReadDeadline(time.Now().Add(500 * time.Millisecond))
				var resp MCPResponse
				if derr := dec.Decode(&resp); derr != nil {
					lastErr = derr
				} else if resp.Error != nil || resp.Result == nil {
					lastErr = fmt.Errorf("unexpected response: %+v", resp)
				} else {
					conn.Close()
					return
				}
			}
			conn.Close()
		} else {
			lastErr = err
		}
		if time.Now().After(deadline) {
			t.Fatalf("slot was not released after slowloris close: %v", lastErr)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func TestOmittedStepTimeoutHonorsManifestTimeout(t *testing.T) {
	e := newTestEngine(t)
	writeTestSkill(t, "slow_manifest", "---\nname: slow_manifest\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\ntimeout: 1\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\nsleep 2\necho '{\"status\":\"success\"}'\n",
	})
	taskPath := filepath.Join(TasksDir, "slow_manifest.yaml")
	writeFile(t, taskPath, "- id: slow_manifest_task\n  name: Slow Manifest\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: call_skill\n      expect:\n        status: success\n      parameters:\n        skill_name: slow_manifest\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	started := time.Now()
	e.executeTask(task)
	elapsed := time.Since(started)
	if task.Status == "completed" {
		t.Fatalf("omitted step timeout ignored manifest timeout: status=%q elapsed=%v", task.Status, elapsed)
	}
	if elapsed > 4*time.Second {
		t.Fatalf("manifest timeout was not applied; elapsed=%v", elapsed)
	}
}

func TestHardwareSkippedRepeatIsTerminal(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_HARDWARE", "0")
	mediaDir := t.TempDir()
	t.Setenv("NORA_MEDIA_DIR", mediaDir)
	writeTestSkill(t, "capture_image", "---\nname: capture_image\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\nrequires_hardware: true\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	outPath := filepath.Join(mediaDir, "skip.jpg")
	taskPath := filepath.Join(TasksDir, "skip_repeat.yaml")
	writeFile(t, taskPath, "- id: skip_repeat\n  name: Skip Repeat\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: capture_image\n      parameters:\n        output_path: "+outPath+"\n      repeat:\n        interval_sec: 0\n        max_iterations: 5\n", 0644)
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		t.Fatalf("load task: %v", err)
	}
	task.SourceFile = taskPath
	e.executeTask(task)
	if task.Status != "skipped" {
		t.Fatalf("status = %q, want skipped", task.Status)
	}
	entries := e.loadRecentExperiments(10)
	if len(entries) != 1 || entries[0].StepsRun != 1 || entries[0].StepsSkipped != 1 {
		t.Fatalf("hardware-skipped repeat must run once, got %+v", entries)
	}
}

func TestNativeHardwareGateAndSafeNativeSkills(t *testing.T) {
	e := newTestEngine(t)
	t.Setenv("NORA_HARDWARE", "0")
	for _, name := range []string{"i2c_scan", "probe_cvitek", "adc_read", "pwm_control", "npu_inspect"} {
		res, err := e.callSkill(name, map[string]interface{}{"channel": "0"}, 5)
		if err != nil {
			t.Fatalf("callSkill(%s) error: %v", name, err)
		}
		if res["status"] != "skipped" {
			t.Fatalf("native hardware skill %s = %#v, want skipped", name, res)
		}
	}
	if res, err := e.executeMCPTool("adc_read", map[string]interface{}{"channel": "0"}); err != nil || res["status"] != "skipped" {
		t.Fatalf("MCP adc_read with hardware absent = %#v err=%v", res, err)
	}
	res, err := e.callSkill("list_skills", nil, 5)
	if err != nil || res["status"] == "skipped" {
		t.Fatalf("list_skills must remain unaffected by hardware gate: %#v err=%v", res, err)
	}
	if _, ok := res["skills"]; !ok {
		t.Fatalf("list_skills result missing skills: %#v", res)
	}
	res, err = e.callSkill("ls_models", nil, 5)
	if err != nil || res["status"] == "skipped" {
		t.Fatalf("ls_models must remain unaffected by hardware gate: %#v err=%v", res, err)
	}
	if _, ok := res["models"]; !ok {
		t.Fatalf("ls_models result missing models: %#v", res)
	}
}

func TestProgramConfigStrictFailClosedAndShipped(t *testing.T) {
	data, err := os.ReadFile("program.yaml")
	if err != nil {
		t.Fatalf("read shipped program.yaml: %v", err)
	}
	cfg, err := parseProgramConfig(data)
	if err != nil {
		t.Fatalf("shipped program.yaml failed strict parse: %v", err)
	}
	if cfg.Metadata.Name == "" || cfg.Constraints.MaxMemoryMB <= 0 {
		t.Fatalf("shipped program.yaml decoded incompletely: %+v", cfg.Metadata)
	}

	e := newTestEngine(t)
	if err := e.loadProgramFile("program.yaml"); err != nil {
		t.Fatalf("loadProgramFile shipped failed: %v", err)
	}
	if e.Program.Constraints.MaxTimeout <= 0 {
		t.Fatalf("shipped constraints max timeout not loaded: %+v", e.Program.Constraints)
	}

	fallback := &Engine{}
	if err := fallback.loadProgramFile(filepath.Join(t.TempDir(), "absent.yaml")); err != nil {
		t.Fatalf("missing program file fallback failed: %v", err)
	}
	if fallback.Program.Metadata.Name != "default-agent" || fallback.Program.Constraints.MaxTimeout != DefaultMaxTimeoutSeconds {
		t.Fatalf("missing-file fallback wrong: %+v", fallback.Program)
	}

	badPath := filepath.Join(t.TempDir(), "bad.yaml")
	writeFile(t, badPath, "metadata:\n  name: x\nunknown_key: true\n", 0644)
	strict := &Engine{}
	strict.Program.Constraints.Readonly = []string{"/protected/*"}
	strict.Program.Constraints.RequiresApproval = []string{"rm"}
	strict.Program.Constraints.MaxTimeout = 7
	if err := strict.loadProgramFile(badPath); err == nil {
		t.Fatal("program.yaml with unknown keys must fail strict parse")
	}
	if strict.Program.Constraints.MaxTimeout != 7 || len(strict.Program.Constraints.Readonly) != 1 || len(strict.Program.Constraints.RequiresApproval) != 1 {
		t.Fatalf("strict parse failure silently dropped constraints/permissions: %+v", strict.Program.Constraints)
	}
	malformed := filepath.Join(t.TempDir(), "malformed.yaml")
	writeFile(t, malformed, "constraints: [unterminated\n", 0644)
	if err := strict.loadProgramFile(malformed); err == nil {
		t.Fatal("malformed program.yaml must fail strict parse")
	}
}

func TestSkillManifestSymlinkRejected(t *testing.T) {
	e := newTestEngine(t)
	dir := writeTestSkill(t, "linked_manifest", "---\nname: linked_manifest\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\n---\n", map[string]string{
		"run.sh": "#!/bin/sh\necho '{\"status\":\"success\"}'\n",
	})
	manifestPath := filepath.Join(dir, "SKILL.md")
	if err := os.Remove(manifestPath); err != nil {
		t.Fatalf("remove manifest: %v", err)
	}
	outside := filepath.Join(t.TempDir(), "outside.md")
	writeFile(t, outside, "---\nname: linked_manifest\nexec_type: shell\ncommand: ./run.sh\n---\n", 0644)
	if err := os.Symlink(outside, manifestPath); err != nil {
		t.Fatalf("symlink manifest: %v", err)
	}
	if _, err := e.loadSkillConfig("linked_manifest"); err == nil {
		t.Fatal("symlinked SKILL.md must be rejected")
	}
	if _, err := e.callSkill("linked_manifest", map[string]interface{}{}, 5); err == nil {
		t.Fatal("callSkill must not follow a symlinked SKILL.md")
	}
}

func TestSubAgentConcurrencyAndTaskIDSelection(t *testing.T) {
	e := newTestEngine(t)
	multiPath := filepath.Join(t.TempDir(), "multi.yaml")
	multi := "- id: first_task\n  name: First\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo first\n- id: second_task\n  name: Second\n  status: pending\n  priority: 5\n  steps:\n    - id: s1\n      action: shell_cmd\n      expect: {}\n      parameters:\n        cmd: echo second\n"
	writeFile(t, multiPath, multi, 0644)
	selected, err := loadOneShotTask(multiPath, "second_task")
	if err != nil || selected.ID != "second_task" {
		t.Fatalf("loadOneShotTask by id = %#v err=%v", selected, err)
	}
	first, err := loadOneShotTask(multiPath)
	if err != nil || first.ID != "first_task" {
		t.Fatalf("loadOneShotTask default = %#v err=%v", first, err)
	}
	if _, err := loadOneShotTask(multiPath, "missing_task"); err == nil {
		t.Fatal("missing --task-id must not silently fall back")
	}

	resultPath := filepath.Join(t.TempDir(), "result.json")
	oldArgs := os.Args
	os.Args = []string{"nora", "--sub-agent", "--task", multiPath, "--task-id", "second_task", "--result", resultPath}
	t.Cleanup(func() { os.Args = oldArgs })
	e.runSubAgentMode()
	var result map[string]interface{}
	if err := json.Unmarshal(readFileBytes(t, resultPath), &result); err != nil {
		t.Fatalf("decode sub-agent result: %v", err)
	}
	if result["task_id"] != "second_task" || result["status"] != "completed" {
		t.Fatalf("sub-agent selected wrong task: %#v", result)
	}

	e2 := newTestEngine(t)
	e2.Program.SubAgents.MaxConcurrent = 1
	started := make(chan []string, 2)
	release := make(chan struct{})
	var startCalls atomic.Int32
	start := func(cmd *exec.Cmd) error {
		startCalls.Add(1)
		started <- append([]string(nil), cmd.Args...)
		<-release
		return fmt.Errorf("boom")
	}
	errCh := make(chan error, 1)
	go func() {
		errCh <- e2.spawnSubAgentWith("tasks.yaml", "task_one", start)
	}()
	var args []string
	select {
	case args = <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("first sub-agent spawn did not reach start")
	}
	joined := strings.Join(args, " ")
	if !strings.Contains(joined, "--task-id") || !strings.Contains(joined, "task_one") {
		t.Fatalf("spawn args missing --task-id: %v", args)
	}
	if err := e2.spawnSubAgentWith("tasks.yaml", "task_two", start); err == nil || !strings.Contains(err.Error(), "max sub-agents") {
		t.Fatalf("concurrent spawn over limit = %v, want max sub-agents error", err)
	}
	close(release)
	if err := <-errCh; err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("first spawn error = %v, want surfaced start error", err)
	}
	if err := e2.spawnSubAgentWith("tasks.yaml", "task_three", start); err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("slot not released after spawn failure: %v", err)
	}
	if got := startCalls.Load(); got != 2 {
		t.Fatalf("start calls = %d, want 2 (reservation not atomic/released)", got)
	}
	e2.mu.Lock()
	reserved := e2.subAgentReserved
	e2.mu.Unlock()
	if reserved != 0 {
		t.Fatalf("reserved sub-agent slots leaked: %d", reserved)
	}
}

func TestSpawnSubtasksConfinement(t *testing.T) {
	e := newTestEngine(t)
	sourceRoot := t.TempDir()
	outsideRoot := t.TempDir()
	writeFile(t, filepath.Join(sourceRoot, "valid.yaml"), "- id: child\n", 0644)
	outsideFile := filepath.Join(outsideRoot, "outside.yaml")
	writeFile(t, outsideFile, "- id: outside\n", 0644)
	if err := os.Symlink(outsideFile, filepath.Join(sourceRoot, "link.yaml")); err != nil {
		t.Fatalf("symlink source: %v", err)
	}
	victim := filepath.Join(outsideRoot, "victim-created.yaml")
	if err := os.Symlink(victim, filepath.Join(TasksDir, "victim.yaml")); err != nil {
		t.Fatalf("symlink target: %v", err)
	}
	writeFile(t, filepath.Join(sourceRoot, "victim.yaml"), "- id: victim\n", 0644)
	parentDir := filepath.Dir(sourceRoot)
	escapeName := filepath.Base(sourceRoot) + "_escape.yaml"
	writeFile(t, filepath.Join(parentDir, escapeName), "- id: escape\n", 0644)

	parent := &Task{
		ID:         "parent",
		SourceFile: filepath.Join(sourceRoot, "parent.yaml"),
		Subtasks: []Subtask{
			{ID: "ok", Name: "ok", File: "valid.yaml"},
			{ID: "abs", Name: "abs", File: outsideFile},
			{ID: "trav", Name: "trav", File: "../" + escapeName},
			{ID: "link", Name: "link", File: "link.yaml"},
			{ID: "victim", Name: "victim", File: "victim.yaml"},
		},
	}
	e.spawnSubtasks(parent)
	data, err := os.ReadFile(filepath.Join(TasksDir, "valid.yaml"))
	if err != nil || string(data) != "- id: child\n" {
		t.Fatalf("valid subtask not copied: data=%q err=%v", string(data), err)
	}
	for _, name := range []string{"outside.yaml", escapeName, "link.yaml"} {
		if _, err := os.Lstat(filepath.Join(TasksDir, name)); err == nil {
			t.Fatalf("rejected subtask %q was copied into tasks dir", name)
		}
	}
	if _, err := os.Lstat(victim); err == nil {
		t.Fatal("dangling target symlink allowed subtask write outside tasks dir")
	}
	if info, err := os.Lstat(filepath.Join(TasksDir, "victim.yaml")); err != nil || info.Mode()&os.ModeSymlink == 0 {
		t.Fatalf("victim target symlink was replaced: info=%v err=%v", info, err)
	}
}
