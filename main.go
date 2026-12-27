package main

// ════════════════════════════════════════════════════════════════════════
// nano-os-agent — Self-Improving Autonomous Research Engine
// Target: SG2002 (LicheeRV Nano, RISC-V C906, NPU 1TOPS)
// ════════════════════════════════════════════════════════════════════════
// Relationship to picoClaw:
//   picoClaw = AI Assistant (Brain)
//   nano-os-agent = Hardware Orchestrator (Nervous System)
//   Communication: Strictly File-Driven (Binary Preference Locking)
// ════════════════════════════════════════════════════════════════════════

import (
	"bufio"
	"bytes"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"image"
	_ "image/jpeg"
	"io"
	"log"
	"math"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"gopkg.in/yaml.v3"
)

const (
	AgentVersion   = "6.8.30"
	BuildTimestamp = "2026-04-21T23:50:00Z"
)

// ════════════════════════════════════════════════════════════════════════
// CONSTANTS
// ════════════════════════════════════════════════════════════════════════

var (
	SkillsDir          = "/root/.picoclaw/workspace/skills"
	TasksDir           = "tasks"
	DefaultCapturePath = "/tmp/capture.jpg"
	ResetTaskStatuses  = true
)

const (
	DefaultFlushInterval = 50
	DefaultContextWindow = 20
	MaxIdleBackoffSecs   = 300
	MaxStateLength       = 300
	MaxImageSizeBytes    = 2 * 1024 * 1024 // 2MB safety limit for LicheeRV Nano (64MB RAM limit)
	ModelInputResolution = 640             // Standard YOLOv8n resolution
	MaxExperimentContext = 5               // last N experiments to include in LLM prompt

	MCPListenAddr       = "127.0.0.1:9600"
	FederatedListenAddr = "127.0.0.1:9601"
	MaxExperiments      = 1000

	MaxCommandTimeoutSeconds  = 3600
	MaxCommandOutputBytes     = 256 * 1024
	MaxMCPRequestBytes        = 1 << 20
	MaxMCPConnections         = 64
	DefaultMaxConcurrentTasks = 4
	MaxImageDimension         = 4096
	MaxImagePixels            = 4_000_000
	MaxDetectionCount         = 64
	MaxPerceptionSamples      = 2_000_000
	MaxFederatedFiles         = 500
	DefaultMaxTimeoutSeconds  = 60
)

// ════════════════════════════════════════════════════════════════════════
// TYPES — Configuration
// ════════════════════════════════════════════════════════════════════════

type ProgramConfig struct {
	Metadata struct {
		Name     string `yaml:"name"`
		Version  string `yaml:"version"`
		Board    string `yaml:"board"`
		SoC      string `yaml:"soc"`
		Arch     string `yaml:"arch"`
		RAMMB    int    `yaml:"ram_mb"`
		SDK      string `yaml:"sdk"`
		Firmware string `yaml:"firmware"`
	} `yaml:"metadata"`
	Goals struct {
		Primary   string   `yaml:"primary"`
		Secondary []string `yaml:"secondary"`
	} `yaml:"goals"`
	ResearchAgenda struct {
		Hypotheses []Hypothesis `yaml:"hypotheses"`
	} `yaml:"research_agenda"`
	Constraints struct {
		Readonly         []string `yaml:"readonly"`
		RequiresApproval []string `yaml:"requires_approval"`
		MaxTimeout       int      `yaml:"max_timeout_seconds"`
		MaxMemoryMB      int      `yaml:"max_memory_mb"`
	} `yaml:"constraints"`
	Metrics  map[string]Metric `yaml:"metrics"`
	Strategy struct {
		MaxRetries     int      `yaml:"max_retries"`
		Recovery       []string `yaml:"recovery"`
		SimplicityBias bool     `yaml:"simplicity_bias"`
		UseLLM         bool     `yaml:"use_llm"`
	} `yaml:"strategy"`
	Experiments struct {
		JournalPath       string `yaml:"journal_path"`
		ArchivePath       string `yaml:"archive_path"`
		ArchiveInterval   int    `yaml:"archive_interval"`
		MaxJournalEntries int    `yaml:"max_journal_entries"`
		MaxArchiveEntries int    `yaml:"max_archive_entries"`
		KeepPolicy        string `yaml:"keep_policy"`
	} `yaml:"experiments"`
	SelfImprovement struct {
		Enabled        bool   `yaml:"enabled"`
		EvolveProgram  bool   `yaml:"evolve_program"`
		EvolveTasks    bool   `yaml:"evolve_tasks"`
		EvolveSkills   bool   `yaml:"evolve_skills"`
		EvolveResearch bool   `yaml:"evolve_research"`
		SkillTemplate  string `yaml:"skill_template"`
		Strategy       string `yaml:"strategy"`
	} `yaml:"self_improvement"`
	SubAgents struct {
		MaxConcurrent  int      `yaml:"max_concurrent"`
		SpawnOn        []string `yaml:"spawn_on"`
		Communication  string   `yaml:"communication"`
		ResultDir      string   `yaml:"result_dir"`
		TimeoutSeconds int      `yaml:"timeout_seconds"`
	} `yaml:"sub_agents"`
	Loop struct {
		NeverStop          bool `yaml:"never_stop"`
		PollInterval       int  `yaml:"poll_interval"`
		ContextWindow      int  `yaml:"context_window"`
		IdleBackoffMax     int  `yaml:"idle_backoff_max"`
		MetricsEveryN      int  `yaml:"metrics_every_n"`
		MaxConcurrentTasks int  `yaml:"max_concurrent_tasks"`
	} `yaml:"loop"`
}

type Hypothesis struct {
	ID         string `yaml:"id"`
	Claim      string `yaml:"claim"`
	Experiment string `yaml:"experiment"`
	Metric     string `yaml:"metric"`
	Status     string `yaml:"status"` // untested, confirmed, refuted, inconclusive
	Priority   int    `yaml:"priority"`
}

type Metric struct {
	Check  string      `yaml:"check"`
	Target interface{} `yaml:"target"`
}

// ════════════════════════════════════════════════════════════════════════
// TYPES — Tasks
// ════════════════════════════════════════════════════════════════════════

type Task struct {
	ID              string    `yaml:"id"`
	Name            string    `yaml:"name"`
	Priority        int       `yaml:"priority"`
	Status          string    `yaml:"status"`
	HypothesisRef   string    `yaml:"hypothesis_ref,omitempty"`
	SuccessCriteria []string  `yaml:"success_criteria"`
	Steps           []Step    `yaml:"steps"`
	Subtasks        []Subtask `yaml:"subtasks"`
	SourceFile      string    `yaml:"-"`
}

type Step struct {
	ID         string                 `yaml:"id"`
	Action     string                 `yaml:"action"`
	Parameters map[string]interface{} `yaml:"parameters"`
	Timeout    int                    `yaml:"timeout"`
	Expect     map[string]interface{} `yaml:"expect"`
	OnFail     string                 `yaml:"on_fail"`
	MaxRetries int                    `yaml:"max_retries"`
	SaveAs     string                 `yaml:"save_as,omitempty"`
	Repeat     *RepeatConfig          `yaml:"repeat,omitempty"`
}

type RepeatConfig struct {
	IntervalSec    int    `yaml:"interval_sec"`
	MaxIterations  int    `yaml:"max_iterations"`
	DurationSec    int    `yaml:"duration_sec"`
	JournalPath    string `yaml:"journal_path"`
	ContinueOnFail bool   `yaml:"continue_on_fail"`
}

type Subtask struct {
	ID   string `yaml:"id"`
	Name string `yaml:"name"`
	File string `yaml:"file"`
}

// ════════════════════════════════════════════════════════════════════════
// TYPES — Perception Atoms
// ════════════════════════════════════════════════════════════════════════

type PerceptionAtom struct {
	ID           int       `json:"id"`
	Class        string    `json:"class"`
	Confidence   float64   `json:"confidence"`
	Centroid     Point     `json:"centroid"`
	Area         float64   `json:"area"`
	Perimeter    float64   `json:"perimeter"`
	Intensity    float64   `json:"intensity"`
	Color        ColorInfo `json:"color"`
	Displacement Delta     `json:"displacement,omitempty"`
}

type ColorInfo struct {
	RGB RGBInfo `json:"rgb"`
	HSV HSVInfo `json:"hsv"`
}

type RGBInfo struct {
	R float64 `json:"r"`
	G float64 `json:"g"`
	B float64 `json:"b"`
}

type HSVInfo struct {
	H float64 `json:"h"`
	S float64 `json:"s"`
	V float64 `json:"v"`
}

type Point struct {
	X float64 `json:"x"`
	Y float64 `json:"y"`
}

type Delta struct {
	DX float64 `json:"dx"`
	DY float64 `json:"dy"`
}

type RawDetection struct {
	Class      string    `json:"class"`
	Confidence float64   `json:"confidence"`
	Box        []float64 `json:"box"` // [x1, y1, x2, y2]
}

// ════════════════════════════════════════════════════════════════════════
// TYPES — Skill Config
// ════════════════════════════════════════════════════════════════════════

type SkillConfig struct {
	Name         string       `yaml:"name"`
	Description  string       `yaml:"description"`
	ExecType     string       `yaml:"exec_type"`
	Command      string       `yaml:"command"`
	Endpoint     string       `yaml:"endpoint"`
	Method       string       `yaml:"method"`
	InputFormat  string       `yaml:"input_format"`
	OutputFormat string       `yaml:"output_format"`
	Timeout      int          `yaml:"timeout"`
	Parameters   []SkillParam `yaml:"parameters"`
	Returns      []string     `yaml:"returns"`
	// RequiresHardware marks a skill that talks to board peripherals: camera,
	// NPU/TPU, audio capture, I2C, GPIO, ADC. The same runtime also runs on a
	// laptop or a cloud VM, where such a skill is skipped with a stated reason
	// rather than failing inside a driver.
	RequiresHardware bool `yaml:"requires_hardware"`
}

type SkillParam struct {
	Name    string      `yaml:"name"`
	Type    string      `yaml:"type"`
	Default interface{} `yaml:"default"`
}

// ════════════════════════════════════════════════════════════════════════
// TYPES — State & Experiment Journal
// ════════════════════════════════════════════════════════════════════════

type State struct {
	CurrentTaskID  string                 `json:"current_task_id"`
	Iteration      int                    `json:"iteration"`
	History        []string               `json:"history"`
	Metrics        map[string]string      `json:"metrics"`
	VisualTruth    string                 `json:"visual_truth"`
	CommandTruth   string                 `json:"command_truth"`
	SkillResults   map[string]interface{} `json:"skill_results"`
	RecentFailures []string               `json:"recent_failures"`
	ExperimentNum  int                    `json:"experiment_num"`
	LastTestedIdx  int                    `json:"last_tested_idx"`
	TaskStatuses   map[string]string      `json:"task_statuses,omitempty"`
}

type ExperimentEntry struct {
	ID            int               `json:"id"`
	Timestamp     string            `json:"timestamp"`
	TaskID        string            `json:"task_id"`
	TaskName      string            `json:"task_name"`
	HypothesisRef string            `json:"hypothesis_ref,omitempty"`
	MetricsBefore map[string]string `json:"metrics_before"`
	MetricsAfter  map[string]string `json:"metrics_after"`
	StepsRun      int               `json:"steps_run"`
	StepsPassed   int               `json:"steps_passed"`
	StepsSkipped  int               `json:"steps_skipped,omitempty"`
	Duration      string            `json:"duration"`
	Verdict       string            `json:"verdict"` // keep, discard, partial
	Summary       string            `json:"summary"`
}

// ════════════════════════════════════════════════════════════════════════
// TYPES — MCP Protocol
// ════════════════════════════════════════════════════════════════════════

type MCPRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      interface{}     `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params,omitempty"`
	Token   string          `json:"token,omitempty"`
}

type MCPResponse struct {
	JSONRPC string      `json:"jsonrpc"`
	ID      interface{} `json:"id"`
	Result  interface{} `json:"result,omitempty"`
	Error   *MCPError   `json:"error,omitempty"`
}

type MCPError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type MCPTool struct {
	Name        string                 `json:"name"`
	Description string                 `json:"description"`
	InputSchema map[string]interface{} `json:"inputSchema"`
}

type MCPToolCallParams struct {
	Name      string                 `json:"name"`
	Arguments map[string]interface{} `json:"arguments,omitempty"`
}

// ════════════════════════════════════════════════════════════════════════
// SECURITY
// ════════════════════════════════════════════════════════════════════════

var dangerousWordPatterns = []string{"reboot", "poweroff", "halt", "shutdown"}
var dangerousSubstringPatterns = []string{
	"sudo ", "sudo\t", "/proc/sys", "init 0", "init 6",
	"mkfs.", "dd if=", "dd of=", "> /dev/sd", "> /dev/mmc",
	"chmod 000", "rm -rf /", "rm -rf /*", ":(){:|:&};:",
}
var obfuscationPatterns = []string{
	"base64 --decode", "base64 -d", "eval $(", "perl -e",
	"/dev/tcp/", "/dev/udp/", "nc -e", "xxd -r",
}
var hardwareCommandBlocks = []struct {
	Pattern    string
	Suggestion string
}{
	{"sensor_test", "Use MCP capture_image, call_skill camera_init, or call_skill vision_state_sync."},
	{"v4l2-ctl", "Use MCP capture_image or call_skill capture_image; the SG2002 camera path is board-specific."},
	{"/dev/video", "Use MCP capture_image or call_skill capture_image instead of direct video device access."},
	{"cvi_tdl_yolo", "Use MCP run_yolo or call_skill run_yolo so model paths, timeouts, and perception atoms are recorded."},
	{"sample_yolov", "Use MCP run_yolo or call_skill run_yolo."},
	{".cvimodel", "Use MCP run_yolo or call_skill run_yolo for NPU model execution."},
	{"i2cset", "Use call_skill gpio_control, adc_read, pwm_control, or a validated hardware skill."},
	{"/sys/class/gpio", "Use call_skill gpio_control."},
	{"/sys/class/pwm", "Use MCP pwm_control or call_skill pwm_control."},
	{"while true", "Use task repeat.interval_sec and journal_path for long-running monitors."},
}

// engineFiles are strictly off-limits for mutation by generated tasks/skills
var engineFiles = []string{
	"main.go", "program.yaml", "state.json", "experiments.jsonl",
	"nano-os-agent", "nora", "program.yaml.tmp",
}

// protectedEnvVars is defense-in-depth: dotenv loading is additionally
// restricted to an explicit allowlist in isAllowedDotEnvKey.
var protectedEnvVars = map[string]bool{
	"PATH": true, "LD_PRELOAD": true, "IFS": true,
	"SHELL": true, "HOME": true, "TMPDIR": true, "TEMP": true, "TMP": true,
	"LD_LIBRARY_PATH": true, "DYLD_LIBRARY_PATH": true, "LD_AUDIT": true,
	"PYTHONPATH": true, "PYTHONSTARTUP": true, "PYTHONHOME": true,
	"GODEBUG": true, "GOMAXPROCS": true, "NORA_HARDWARE": true,
	"NORA_STATE_DIR": true, "NORA_EVIDENCE_JOURNAL": true,
	"NORA_JOURNAL_DIRS": true, "NORA_MCP_LISTEN": true,
	"NORA_FEDERATED_LISTEN": true, "NORA_API_TOKEN": true,
	"NORA_ALLOW_PYTHON_CODE": true,
}

var dotEnvAllowlist = map[string]bool{
	"GOIDANICH_REPO": true,
	"NORA_MEDIA_DIR": true,
	"TZ":             true,
	"LANG":           true,
	"LC_ALL":         true,
}

func isAllowedDotEnvKey(key string) bool {
	if !regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`).MatchString(key) {
		return false
	}
	if protectedEnvVars[key] {
		return false
	}
	return dotEnvAllowlist[key]
}

func isSecretEnvKey(key string) bool {
	upper := strings.ToUpper(strings.TrimSpace(key))
	if upper == "NORA_API_TOKEN" {
		return true
	}
	for _, marker := range []string{"TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "PRIVATE_KEY", "CREDENTIAL"} {
		if strings.Contains(upper, marker) {
			return true
		}
	}
	return false
}

func scrubSecretEnv(env []string) []string {
	out := make([]string, 0, len(env))
	for _, entry := range env {
		key, _, found := strings.Cut(entry, "=")
		if found && isSecretEnvKey(key) {
			continue
		}
		out = append(out, entry)
	}
	return out
}

// allowedShellPrograms is the narrow allowlist for shell_cmd. Commands are
// executed directly with exec.Command (never through a shell), and shell
// metacharacters are rejected before tokenization.
var allowedShellPrograms = map[string]bool{
	"echo": true,
}

// exactSafeShellCommands are the only non-echo argv vectors required by the
// shipped tasks. Matching the full argv prevents mutating flags from slipping in.
var exactSafeShellCommands = map[string]bool{
	"amixer -Dhw:0 contents":   true,
	"ls -lh /tmp/test_mic.wav": true,
}

var sensitivePathPrefixes = []string{
	"/proc", "/sys", "/dev", "/etc", "/private/etc", "/boot",
	"/root", "/private/var/root",
}

func isShellMetaRune(r rune) bool {
	switch r {
	case ';', '|', '&', '<', '>', '(', ')', '$', '`', '{', '}', '[', ']',
		'*', '?', '!', '~', '\n', '\r', '\x00', '\\':
		return true
	}
	return false
}

func tokenizeSafeShell(cmdStr string) ([]string, error) {
	var tokens []string
	var current strings.Builder
	inToken := false
	var quote rune
	for _, r := range cmdStr {
		if quote != 0 {
			if r == quote {
				quote = 0
				continue
			}
			if r == '\n' || r == '\r' || r == '\x00' || r == '$' || r == '`' || r == '\\' {
				return nil, fmt.Errorf("shell metacharacter %q is not allowed", r)
			}
			current.WriteRune(r)
			continue
		}
		if r == ' ' || r == '\t' {
			if inToken {
				tokens = append(tokens, current.String())
				current.Reset()
				inToken = false
			}
			continue
		}
		if r == '\'' || r == '"' {
			quote = r
			inToken = true
			continue
		}
		if isShellMetaRune(r) {
			return nil, fmt.Errorf("shell metacharacter %q is not allowed", r)
		}
		current.WriteRune(r)
		inToken = true
	}
	if quote != 0 {
		return nil, fmt.Errorf("unterminated quote")
	}
	if inToken {
		tokens = append(tokens, current.String())
	}
	return tokens, nil
}

func hasParentTraversal(path string) bool {
	for _, part := range strings.FieldsFunc(path, func(r rune) bool { return r == '/' || r == '\\' }) {
		if part == ".." {
			return true
		}
	}
	return false
}

func validateShellPathArg(e *Engine, arg string) error {
	if strings.ContainsRune(arg, 0) {
		return fmt.Errorf("path contains NUL")
	}
	if hasParentTraversal(arg) {
		return fmt.Errorf("path traversal is not allowed: %q", arg)
	}
	pathLike := filepath.IsAbs(arg) || strings.ContainsAny(arg, `/\`)
	if !pathLike {
		// Ordinary shell words such as "contents" or "hello" are not paths.
		// Do not resolve them against the current directory (where stateDir
		// defaults to ".") or they look like paths inside a protected state
		// directory. Still reject bare engine/secret filenames.
		base := filepath.Base(arg)
		for _, f := range engineFiles {
			if base == f {
				return fmt.Errorf("engine file %q is protected", base)
			}
		}
		if base == ".env" {
			return fmt.Errorf(".env is protected")
		}
		if e != nil && e.isReadonly(arg) {
			return fmt.Errorf("path %q is readonly", arg)
		}
		return nil
	}
	cleaned := filepath.Clean(arg)
	abs, err := filepath.Abs(cleaned)
	if err != nil {
		return fmt.Errorf("invalid path %q: %v", arg, err)
	}
	resolved, err := resolvePathForMedia(arg)
	if err != nil {
		return fmt.Errorf("path %q rejected: %v", arg, err)
	}
	if filepath.IsAbs(arg) || strings.ContainsAny(arg, `/\`) {
		if e == nil || !pathWithinAnyRoots(e.mediaRoots(), resolved) {
			return fmt.Errorf("path %q is outside allowed media directories", arg)
		}
	}
	for _, candidate := range []string{cleaned, abs, resolved} {
		base := filepath.Base(candidate)
		for _, f := range engineFiles {
			if base == f {
				return fmt.Errorf("engine file %q is protected", base)
			}
		}
		if base == ".env" {
			return fmt.Errorf(".env is protected")
		}
		for _, prefix := range sensitivePathPrefixes {
			if candidate == prefix || strings.HasPrefix(candidate, prefix+"/") {
				return fmt.Errorf("path %q is protected", candidate)
			}
		}
		if e != nil && e.isReadonly(candidate) {
			return fmt.Errorf("path %q is readonly", candidate)
		}
	}
	if e != nil {
		for _, protectedDir := range []string{e.stateDir, SkillsDir, TasksDir} {
			if protectedDir == "" {
				continue
			}
			absDir, derr := filepath.Abs(protectedDir)
			if derr != nil {
				continue
			}
			if realDir, rerr := filepath.EvalSymlinks(absDir); rerr == nil {
				absDir = realDir
			}
			if isPathWithin(absDir, resolved) || isPathWithin(absDir, abs) {
				return fmt.Errorf("path %q is inside a protected directory", arg)
			}
		}
	}
	return nil
}

func validateSafeShellArgs(e *Engine, program string, args []string) error {
	for _, arg := range args {
		if arg == "" {
			return fmt.Errorf("empty argument is not allowed")
		}
		if strings.HasPrefix(arg, "-") {
			lower := strings.ToLower(arg)
			if arg == "--" || strings.ContainsAny(arg, `/\`) || strings.Contains(arg, "..") ||
				strings.Contains(arg, "=") || strings.HasPrefix(lower, "-f") ||
				strings.Contains(lower, "file") || strings.Contains(lower, "output") {
				return fmt.Errorf("option %q is not allowed", arg)
			}
			continue
		}
		if err := validateShellPathArg(e, arg); err != nil {
			return err
		}
	}
	return nil
}

func parseSafeShellCommand(cmdStr string, e *Engine) ([]string, error) {
	if strings.TrimSpace(cmdStr) == "" {
		return nil, fmt.Errorf("empty command")
	}
	if reason := hardwareBoundaryReason(cmdStr); reason != "" {
		return nil, fmt.Errorf("%s", reason)
	}
	if e != nil {
		lower := strings.ToLower(cmdStr)
		for _, p := range e.Program.Constraints.RequiresApproval {
			if p != "" && strings.Contains(lower, strings.ToLower(p)) {
				return nil, fmt.Errorf("command requires explicit approval: %q", p)
			}
		}
	}
	tokens, err := tokenizeSafeShell(cmdStr)
	if err != nil {
		return nil, err
	}
	if len(tokens) == 0 {
		return nil, fmt.Errorf("empty command")
	}
	program := tokens[0]
	if strings.ContainsAny(program, `/\`) {
		return nil, fmt.Errorf("program path %q is not allowed; use an allowlisted command name", program)
	}
	exact := exactSafeShellCommands[strings.Join(tokens, " ")]
	if !allowedShellPrograms[program] && !exact {
		return nil, fmt.Errorf("program %q is not in the shell allowlist", program)
	}
	if err := validateSafeShellArgs(e, program, tokens[1:]); err != nil {
		return nil, err
	}
	return tokens, nil
}

func isWordMatch(cmd, word string) bool {
	lower, target := strings.ToLower(cmd), strings.ToLower(word)
	idx := 0
	for {
		pos := strings.Index(lower[idx:], target)
		if pos < 0 {
			return false
		}
		absPos := idx + pos
		beforeOK := absPos == 0 || !isAlphanumeric(lower[absPos-1])
		afterOK := absPos+len(target) >= len(lower) || !isAlphanumeric(lower[absPos+len(target)])
		if beforeOK && afterOK {
			return true
		}
		idx = absPos + 1
	}
}

func isAlphanumeric(c byte) bool {
	return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_'
}

func extractWriteTargets(cmdStr string) []string {
	var targets []string
	for _, m := range regexp.MustCompile(`>{1,2}\s*(/\S+)`).FindAllStringSubmatch(cmdStr, -1) {
		if m[1] != "/dev/null" {
			targets = append(targets, filepath.Clean(m[1]))
		}
	}
	return targets
}

func hardwareBoundaryReason(cmdStr string) string {
	lower := strings.ToLower(cmdStr)
	for _, block := range hardwareCommandBlocks {
		if strings.Contains(lower, strings.ToLower(block.Pattern)) {
			return fmt.Sprintf("hardware command %q must go through nano-os-agent. %s", block.Pattern, block.Suggestion)
		}
	}
	return ""
}

func (e *Engine) isApproved(cmdStr string) bool {
	lower := strings.ToLower(cmdStr)
	for _, p := range e.Program.Constraints.RequiresApproval {
		if p != "" && strings.Contains(lower, strings.ToLower(p)) {
			return false
		}
	}
	_, err := parseSafeShellCommand(cmdStr, e)
	return err == nil
}

func (e *Engine) isReadonly(path string) bool {
	cleaned := filepath.Clean(path)
	if resolved, err := filepath.EvalSymlinks(cleaned); err == nil {
		cleaned = filepath.Clean(resolved)
	}
	for _, pattern := range e.Program.Constraints.Readonly {
		cleanPattern := filepath.Clean(pattern)
		if matched, _ := filepath.Match(cleanPattern, cleaned); matched {
			return true
		}
		if strings.HasSuffix(pattern, "*") &&
			strings.HasPrefix(cleaned, strings.TrimSuffix(cleanPattern, "*")) {
			return true
		}
	}
	// Engine infrastructure is always readonly to the agent's tasks
	base := filepath.Base(cleaned)
	for _, f := range engineFiles {
		if base == f {
			return true
		}
	}
	return false
}

// isSafeMetricCheck validates the narrow shell subset used by operator-owned
// program.yaml metric checks ("test ... && echo ... || echo ...").
func isSafeMetricCheck(cmdStr string) bool {
	if strings.TrimSpace(cmdStr) == "" {
		return false
	}
	if strings.ContainsAny(cmdStr, ";\n\r\x00<>()$`{}[]*?!~'\"\\") {
		return false
	}
	fields := strings.Fields(cmdStr)
	if len(fields) == 0 {
		return false
	}
	segmentStart := true
	for _, f := range fields {
		if f == "&&" || f == "||" {
			if segmentStart {
				return false
			}
			segmentStart = true
			continue
		}
		if segmentStart {
			if f != "test" && f != "echo" {
				return false
			}
			segmentStart = false
			continue
		}
		if !regexp.MustCompile(`^[A-Za-z0-9_./:=+@%-]+$`).MatchString(f) {
			return false
		}
	}
	return !segmentStart
}

func shellEscape(s string) string {
	return "'" + strings.ReplaceAll(s, "'", "'\\''") + "'"
}

// ════════════════════════════════════════════════════════════════════════
// UTILITY HELPERS
// ════════════════════════════════════════════════════════════════════════

func resolveTimeout(values ...int) int {
	for _, v := range values {
		if v > 0 {
			return v
		}
	}
	return DefaultMaxTimeoutSeconds
}

// clampTimeout enforces maxSeconds as a hard upper bound and an absolute
// sanity ceiling so a request can never ask for an unbounded sleep.
func clampTimeout(requested, maxSeconds int) int {
	if requested <= 0 {
		requested = DefaultMaxTimeoutSeconds
	}
	limit := maxSeconds
	if limit <= 0 {
		limit = DefaultMaxTimeoutSeconds
	}
	if limit > MaxCommandTimeoutSeconds {
		limit = MaxCommandTimeoutSeconds
	}
	if requested > limit {
		requested = limit
	}
	if requested <= 0 {
		requested = 1
	}
	return requested
}

func paramInt(p map[string]interface{}, k string, d int) int {
	if v, ok := p[k].(int); ok && v > 0 {
		return v
	}
	if v, ok := p[k].(float64); ok && v > 0 {
		if n := int(v); n > 0 {
			return n
		}
	}
	if v, ok := p[k].(string); ok {
		if n, e := strconv.Atoi(v); e == nil && n > 0 {
			return n
		}
	}
	return d
}

func paramString(p map[string]interface{}, k, d string) string {
	if v, ok := p[k].(string); ok && v != "" {
		return v
	}
	return d
}

func paramBool(p map[string]interface{}, k string, d bool) bool {
	v, ok := p[k]
	if !ok {
		return d
	}
	// Match the skill-side as_bool() semantics: boolean true, "1"/"true"/
	// "yes"/"on" (case-insensitive), and numeric 1/non-zero values are truthy.
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		switch strings.ToLower(strings.TrimSpace(x)) {
		case "1", "true", "yes", "on":
			return true
		default:
			return false
		}
	case int:
		return x != 0
	case int8:
		return x != 0
	case int16:
		return x != 0
	case int32:
		return x != 0
	case int64:
		return x != 0
	case uint:
		return x != 0
	case uint8:
		return x != 0
	case uint16:
		return x != 0
	case uint32:
		return x != 0
	case uint64:
		return x != 0
	case float32:
		return x != 0
	case float64:
		return x != 0
	case []interface{}:
		return len(x) > 0
	case map[string]interface{}:
		return len(x) > 0
	default:
		// Unknown non-nil values are treated as truthy so write confinement
		// fails safe rather than letting a skill parse a capture request.
		return true
	}
}

func truncateString(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n] + "..."
}

func normalizeSkillResult(result map[string]interface{}, err error) map[string]interface{} {
	if result == nil {
		result = make(map[string]interface{})
	}
	if _, ok := result["status"]; !ok {
		if err != nil {
			result["status"] = "error"
		} else {
			result["status"] = "success"
		}
	}
	if parseErr, _ := result["parse_error"].(string); parseErr != "" {
		result["status"] = "error"
	}
	if err != nil {
		if status, _ := result["status"].(string); status == "" || status == "success" || status == "ok" {
			result["status"] = "error"
		}
		if _, ok := result["message"]; !ok {
			result["message"] = err.Error()
		}
	}
	return result
}

func cloneResultMap(result map[string]interface{}) map[string]interface{} {
	if result == nil {
		return nil
	}
	copied := make(map[string]interface{}, len(result))
	for k, v := range result {
		copied[k] = v
	}
	return copied
}

// ════════════════════════════════════════════════════════════════════════
// NATIVE SKILLS
// ════════════════════════════════════════════════════════════════════════

type NativeSkillFunc func(e *Engine, params map[string]interface{}) (map[string]interface{}, error)

var nativeSkills map[string]NativeSkillFunc

func init() {
	nativeSkills = map[string]NativeSkillFunc{
		"i2c_scan":          nativeI2CScan,
		"probe_cvitek":      nativeProbeCvitek,
		"list_skills":       nativeListSkills,
		"adc_read":          nativeADCRead,
		"pwm_control":       nativePWMControl,
		"npu_inspect":       nativeNPUInspect,
		"dummy_led_verify":  nativeDummyVerify,
		"vision_state_sync": nativeVisionSync,
		"ls_models":         nativeListModels,
	}
}

// ════════════════════════════════════════════════════════════════════════
// AUTO-SKILL GENERATION
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) callSkillWithAutoGenerate(name string, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	result, err := e.callSkill(name, params, timeout)
	if err == nil {
		return result, nil
	}

	// 1. If it's a native hardware skill, we NEVER auto-generate.
	if _, isNative := nativeSkills[name]; isNative {
		return nil, err
	}

	if !e.Program.SelfImprovement.EvolveSkills {
		return nil, fmt.Errorf("skill %q not found and evolution is disabled", name)
	}

	log.Printf("🧠 Skill %q not found. Waiting for picoClaw (Brain) to provide it via files...", name)
	return nil, fmt.Errorf("skill %q missing: standing by for file-driven evolution", name)
}

func (e *Engine) executeExternalSkill(name string, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	config, err := e.loadSkillConfig(name)
	if err != nil {
		return nil, fmt.Errorf("skill %q not found: %v", name, err)
	}
	t := clampTimeout(resolveTimeout(timeout, config.Timeout), e.Program.Constraints.MaxTimeout)
	params = e.applySkillDefaults(config, params)
	if config.RequiresHardware {
		params, err = e.sanitizeSkillMediaParams(name, params)
		if err != nil {
			return nil, err
		}
	}
	if config.RequiresHardware && !hasBoardHardware() {
		log.Printf("⏭️  Skill %q skipped: requires board hardware, none present on this host", name)
		return hardwareSkippedSkillResult(name), nil
	}

	var result map[string]interface{}
	switch config.ExecType {
	case "shell":
		result, err = e.executeShellSkill(config, params, t)
	case "python":
		result, err = e.executePythonSkill(config, params, t)
	case "api":
		result, err = e.executeAPISkill(config, params, t)
	case "native":
		handlerName := config.Command
		if handlerName == "" {
			handlerName = config.Name
		}
		if nativeSkillRequiresHardware(handlerName) && !hasBoardHardware() {
			log.Printf("⏭️  Native skill %q skipped: requires board hardware, none present on this host", name)
			return hardwareSkippedSkillResult(name), nil
		}
		handler, ok := nativeSkills[handlerName]
		if !ok {
			return nil, fmt.Errorf("native skill %q not found for %s", handlerName, name)
		}
		result, err = handler(e, params)
	default:
		return nil, fmt.Errorf("unknown exec_type %q for skill %s", config.ExecType, name)
	}
	result = normalizeSkillResult(result, err)
	if result != nil {
		e.mu.Lock()
		e.State.SkillResults[name] = cloneResultMap(result)
		e.mu.Unlock()
		e.markStateDirty()
	}
	return result, err
}

func (e *Engine) verifyGeneratedSkill(script string) bool {
	lower := strings.ToLower(script)
	// Block destructive patterns and engine file access
	for _, p := range dangerousSubstringPatterns {
		if strings.Contains(lower, strings.ToLower(p)) {
			return false
		}
	}
	for _, f := range engineFiles {
		if strings.Contains(lower, f) {
			return false
		}
	}
	// Must contain a JSON output pattern to be valid skill
	if !strings.Contains(script, "{") || !strings.Contains(script, "}") {
		return false
	}
	return true
}

func extractJSON(s string) string {
	start := strings.Index(s, "{")
	end := strings.LastIndex(s, "}")
	if start == -1 || end == -1 || start >= end {
		return s
	}
	return s[start : end+1]
}

// ════════════════════════════════════════════════════════════════════════
// FEDERATED SERVER
// ════════════════════════════════════════════════════════════════════════

func isLoopbackListen(addr string) bool {
	host, _, err := net.SplitHostPort(strings.TrimSpace(addr))
	if err != nil {
		return false
	}
	if host == "" {
		return false
	}
	if strings.EqualFold(host, "localhost") {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

func resolveListenConfig(envAddr, envName, defaultAddr string) (string, string, error) {
	addr := strings.TrimSpace(envAddr)
	if addr == "" {
		addr = defaultAddr
	}
	token := strings.TrimSpace(os.Getenv("NORA_API_TOKEN"))
	if !isLoopbackListen(addr) && token == "" {
		return "", "", fmt.Errorf("%s=%q is not a loopback address; NORA_API_TOKEN is required for non-loopback listeners", envName, addr)
	}
	return addr, token, nil
}

func resolveMCPListenConfig() (string, string, error) {
	return resolveListenConfig(os.Getenv("NORA_MCP_LISTEN"), "NORA_MCP_LISTEN", MCPListenAddr)
}

func resolveFederatedListenConfig() (string, string, error) {
	return resolveListenConfig(os.Getenv("NORA_FEDERATED_LISTEN"), "NORA_FEDERATED_LISTEN", FederatedListenAddr)
}

func (e *Engine) authToken() string {
	if e != nil {
		e.mu.Lock()
		token := e.apiToken
		e.mu.Unlock()
		if token != "" {
			return token
		}
	}
	return strings.TrimSpace(os.Getenv("NORA_API_TOKEN"))
}

func constantTimeTokenMatch(got, want string) bool {
	if want == "" {
		return true
	}
	if len(got) != len(want) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(got), []byte(want)) == 1
}

func (e *Engine) federatedAuth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		want := e.authToken()
		if want != "" {
			header := r.Header.Get("Authorization")
			got := ""
			if strings.HasPrefix(header, "Bearer ") {
				got = strings.TrimPrefix(header, "Bearer ")
			}
			if !constantTimeTokenMatch(got, want) {
				w.Header().Set("WWW-Authenticate", "Bearer")
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

func (e *Engine) federatedStoreDir(name string) string {
	base := e.stateDir
	if base == "" {
		base = "."
	}
	return filepath.Join(base, name)
}

func pruneFederatedDir(dir string, maxFiles int) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	if maxFiles <= 0 {
		maxFiles = MaxFederatedFiles
	}
	if len(entries) <= maxFiles {
		return
	}
	sort.Slice(entries, func(i, j int) bool {
		infoI, _ := entries[i].Info()
		infoJ, _ := entries[j].Info()
		if infoI == nil || infoJ == nil {
			return entries[i].Name() < entries[j].Name()
		}
		return infoI.ModTime().Before(infoJ.ModTime())
	})
	for _, ent := range entries[:len(entries)-maxFiles] {
		os.Remove(filepath.Join(dir, ent.Name()))
	}
}

func (e *Engine) startFederatedServer() error {
	addr, token, err := resolveFederatedListenConfig()
	if err != nil {
		return err
	}
	e.mu.Lock()
	e.apiToken = token
	e.mu.Unlock()
	handler := e.federatedHandler()
	server := &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    16 * 1024,
	}
	go func() {
		log.Printf("🌐 Starting Federated Server on %s", addr)
		if err := server.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Printf("⚠️ Federated server error: %v", err)
		}
	}()
	return nil
}

func (e *Engine) StartFederatedServer() {
	if err := e.startFederatedServer(); err != nil {
		log.Fatalf("❌ Federated server refused to start: %v", err)
	}
}

func (e *Engine) federatedHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/federated/push", e.handleFederatedPush)
	mux.HandleFunc("/federated/pull", e.handleFederatedPull)
	mux.HandleFunc("/contagion/alert", e.handleContagionAlert)
	return e.federatedAuth(mux)
}

func (e *Engine) storeFederatedBody(w http.ResponseWriter, r *http.Request, subdir, prefix string) error {
	if r.Method != "POST" {
		return fmt.Errorf("method not allowed")
	}
	r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
	body, err := io.ReadAll(r.Body)
	if err != nil {
		return err
	}
	if !json.Valid(body) {
		return fmt.Errorf("invalid json body")
	}
	dir := e.federatedStoreDir(subdir)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	pruneFederatedDir(dir, MaxFederatedFiles-1)
	filename := filepath.Join(dir, fmt.Sprintf("%s_%d.json", prefix, time.Now().UnixNano()))
	if err := os.WriteFile(filename, body, 0600); err != nil {
		return err
	}
	return nil
}

func (e *Engine) handleFederatedPush(w http.ResponseWriter, r *http.Request) {
	if r.Method != "POST" {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	if err := e.storeFederatedBody(w, r, "federated_incoming", "push"); err != nil {
		if strings.Contains(err.Error(), "request body too large") {
			http.Error(w, "payload too large", http.StatusRequestEntityTooLarge)
			return
		}
		http.Error(w, "rejected: "+err.Error(), http.StatusBadRequest)
		return
	}
	w.WriteHeader(http.StatusOK)
	fmt.Fprintf(w, `{"status":"accepted"}`)
}

func (e *Engine) handleFederatedPull(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	modelPath := "/root/models/residual_local.json"
	info, err := os.Lstat(modelPath)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	if info.Size() > 1<<20 {
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		return
	}
	data, err := os.ReadFile(modelPath)
	if err != nil {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Write(data)
}

func (e *Engine) handleContagionAlert(w http.ResponseWriter, r *http.Request) {
	if r.Method != "POST" {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	if err := e.storeFederatedBody(w, r, "contagion_alerts", "alert"); err != nil {
		if strings.Contains(err.Error(), "request body too large") {
			http.Error(w, "payload too large", http.StatusRequestEntityTooLarge)
			return
		}
		http.Error(w, "rejected: "+err.Error(), http.StatusBadRequest)
		return
	}
	w.WriteHeader(http.StatusOK)
	fmt.Fprintf(w, `{"status":"stored"}`)
}

func nativeI2CScan(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	bus := paramString(params, "bus", "1")
	if !regexp.MustCompile(`^[0-9]{1,2}$`).MatchString(bus) {
		return nil, fmt.Errorf("invalid I2C bus %q", bus)
	}
	out, err := runCommandWithTimeout(10, "i2cdetect", "-y", bus)
	count := 0
	var addrs []string
	for _, line := range strings.Split(out, "\n") {
		for _, f := range strings.Fields(line) {
			if f != "--" && f != "UU" && len(f) == 2 {
				if _, e := strconv.ParseInt(f, 16, 64); e == nil {
					count++
					addrs = append(addrs, "0x"+f)
				}
			}
		}
	}
	return map[string]interface{}{"count": count, "addresses": addrs, "raw": out}, err
}

func (e *Engine) readAndAnalyzeImage(imagePath string, detections []RawDetection, samplingStep int) []PerceptionAtom {
	atoms, err := e.readAndAnalyzeImageChecked(imagePath, detections, samplingStep)
	if err != nil {
		log.Printf("⚠️ Perception failed: %v", err)
		return nil
	}
	return atoms
}

func (e *Engine) readAndAnalyzeImageChecked(imagePath string, detections []RawDetection, samplingStep int) ([]PerceptionAtom, error) {
	stat, err := os.Stat(imagePath)
	if err != nil {
		return nil, fmt.Errorf("stat image: %w", err)
	}
	if !stat.Mode().IsRegular() {
		return nil, fmt.Errorf("image %s is not a regular file", imagePath)
	}
	if stat.Size() > int64(MaxImageSizeBytes) {
		return nil, fmt.Errorf("image %s (%d bytes) exceeds MaxImageSizeBytes (%d)", imagePath, stat.Size(), MaxImageSizeBytes)
	}
	if samplingStep < 1 {
		return nil, fmt.Errorf("sampling_step must be >= 1, got %d", samplingStep)
	}
	if len(detections) > MaxDetectionCount {
		return nil, fmt.Errorf("too many detections (%d > %d)", len(detections), MaxDetectionCount)
	}

	f, err := os.Open(imagePath)
	if err != nil {
		return nil, fmt.Errorf("open image: %w", err)
	}
	defer f.Close()

	// Decode only the header first: a tiny JPEG can declare enormous
	// dimensions and force a huge allocation in image.Decode.
	cfg, _, err := image.DecodeConfig(io.LimitReader(f, int64(MaxImageSizeBytes)))
	if err != nil {
		return nil, fmt.Errorf("decode image header: %w", err)
	}
	if cfg.Width <= 0 || cfg.Height <= 0 {
		return nil, fmt.Errorf("invalid image dimensions %dx%d", cfg.Width, cfg.Height)
	}
	if cfg.Width > MaxImageDimension || cfg.Height > MaxImageDimension ||
		int64(cfg.Width)*int64(cfg.Height) > int64(MaxImagePixels) {
		return nil, fmt.Errorf("image dimensions %dx%d exceed bounds (%dx%d, %d pixels)",
			cfg.Width, cfg.Height, MaxImageDimension, MaxImageDimension, MaxImagePixels)
	}
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, fmt.Errorf("rewind image: %w", err)
	}
	img, _, err := image.Decode(io.LimitReader(f, int64(MaxImageSizeBytes)))
	if err != nil {
		return nil, fmt.Errorf("decode image: %w", err)
	}
	if ModelInputResolution <= 0 {
		return nil, fmt.Errorf("ModelInputResolution is invalid")
	}

	bounds := img.Bounds()
	sampleBudget := MaxPerceptionSamples
	atoms := make([]PerceptionAtom, 0, len(detections))
	for i, d := range detections {
		if len(d.Box) < 4 {
			log.Printf("⚠️ Malformed box in detection %d: %v", i, d.Box)
			continue
		}
		for _, v := range []float64{d.Box[0], d.Box[1], d.Box[2], d.Box[3], d.Confidence} {
			if math.IsNaN(v) || math.IsInf(v, 0) {
				return nil, fmt.Errorf("detection %d contains a non-finite number", i)
			}
		}
		for _, v := range d.Box[:4] {
			if math.Abs(v) > 1_000_000 {
				return nil, fmt.Errorf("detection %d box coordinate out of range", i)
			}
		}

		x1, y1, x2, y2 := int(d.Box[0]), int(d.Box[1]), int(d.Box[2]), int(d.Box[3])
		if x1 < bounds.Min.X {
			x1 = bounds.Min.X
		}
		if y1 < bounds.Min.Y {
			y1 = bounds.Min.Y
		}
		if x2 > bounds.Max.X {
			x2 = bounds.Max.X
		}
		if y2 > bounds.Max.Y {
			y2 = bounds.Max.Y
		}
		bw, bh := x2-x1, y2-y1
		if bw > 0 && bh > 0 {
			cols := (bw + samplingStep - 1) / samplingStep
			rows := (bh + samplingStep - 1) / samplingStep
			samples := cols * rows
			if samples > sampleBudget {
				return nil, fmt.Errorf("perception sample budget exceeded (%d > %d)", samples, sampleBudget)
			}
			sampleBudget -= samples
		}

		atom := PerceptionAtom{
			ID:         i + 1,
			Class:      d.Class,
			Confidence: d.Confidence,
			Centroid: Point{
				X: (d.Box[0] + d.Box[2]) / 2 / float64(ModelInputResolution),
				Y: (d.Box[1] + d.Box[3]) / 2 / float64(ModelInputResolution),
			},
			Area:      math.Abs((d.Box[2]-d.Box[0])*(d.Box[3]-d.Box[1])) / float64(ModelInputResolution*ModelInputResolution),
			Perimeter: 2 * (math.Abs(d.Box[2]-d.Box[0]) + math.Abs(d.Box[3]-d.Box[1])) / float64(ModelInputResolution),
		}

		intensity, colors := analyzeRegion(img, x1, y1, x2, y2, samplingStep)
		atom.Intensity = intensity
		atom.Color = colors

		// Calculate displacement (motion vector)
		e.mu.Lock()
		if last, ok := e.lastCentroids[d.Class]; ok {
			atom.Displacement = Delta{
				DX: atom.Centroid.X - last.X,
				DY: atom.Centroid.Y - last.Y,
			}
		}
		// Update memory for next frame
		e.lastCentroids[d.Class] = atom.Centroid
		e.mu.Unlock()

		atoms = append(atoms, atom)
	}
	return atoms, nil
}

func analyzeRegion(img image.Image, x1, y1, x2, y2, step int) (float64, ColorInfo) {
	bounds := img.Bounds()
	if x1 < bounds.Min.X {
		x1 = bounds.Min.X
	}
	if y1 < bounds.Min.Y {
		y1 = bounds.Min.Y
	}
	if x2 > bounds.Max.X {
		x2 = bounds.Max.X
	}
	if y2 > bounds.Max.Y {
		y2 = bounds.Max.Y
	}

	var totalI, totalR, totalG, totalB uint64
	var count uint64

	// Default step is 4 (1/16 pixels).
	if step < 1 {
		step = 1
	}
	for y := y1; y < y2; y += step {
		for x := x1; x < x2; x += step {
			r, g, b, _ := img.At(x, y).RGBA()
			r8, g8, b8 := uint8(r>>8), uint8(g>>8), uint8(b>>8)

			totalR += uint64(r8)
			totalG += uint64(g8)
			totalB += uint64(b8)
			totalI += uint64(r8+g8+b8) / 3
			count++
		}
	}

	if count == 0 {
		return 0, ColorInfo{}
	}

	avgR := float64(totalR) / float64(count)
	avgG := float64(totalG) / float64(count)
	avgB := float64(totalB) / float64(count)

	h, s, v := rgbToHsv(avgR, avgG, avgB)

	return float64(totalI) / float64(count), ColorInfo{
		RGB: RGBInfo{R: avgR, G: avgG, B: avgB},
		HSV: HSVInfo{H: h, S: s, V: v},
	}
}

func rgbToHsv(r, g, b float64) (h, s, v float64) {
	min := math.Min(math.Min(r, g), b)
	max := math.Max(math.Max(r, g), b)
	v = max / 255.0
	delta := max - min

	if max > 0 {
		s = delta / max
	} else {
		return 0, 0, 0
	}

	if delta == 0 {
		return 0, s, v
	}

	if r == max {
		h = (g - b) / delta
	} else if g == max {
		h = 2 + (b-r)/delta
	} else {
		h = 4 + (r-g)/delta
	}

	h *= 60
	if h < 0 {
		h += 360
	}
	return h, s, v
}

func nativeNPUInspect(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	requestedModel := paramString(params, "model_path", "/root/models/yolov8n_coco_320.cvimodel")
	modelPath := e.resolveModelPath(requestedModel)
	binPath := e.resolveBinaryPath("cvimodel_tool")

	// Format: cvimodel_tool --action <ACTION> --input <INPUT_FILE>
	args := []string{"--action", "info", "--input"}
	if modelPath != "" {
		args = append(args, modelPath)
	} else {
		return nil, fmt.Errorf("model_path required for NPU inspection")
	}

	// Model Validation (Safe)
	if info, err := os.Stat(modelPath); err != nil {
		return nil, fmt.Errorf("NPU model file %s not found. Check your board installation.", modelPath)
	} else if info.Size() < 100 {
		return nil, fmt.Errorf("NPU model file %s is invalid/too small (size: %d bytes)", modelPath, info.Size())
	}

	if binPath == "" {
		return nil, fmt.Errorf("cvimodel_tool binary not found")
	}
	cmd := exec.Command(binPath, args...)
	sdkPatch := "/root/libs_patch"
	cmd.Env = append(scrubSecretEnv(os.Environ()),
		"LD_LIBRARY_PATH="+sdkPatch+"/lib:"+sdkPatch+"/middleware_v2:"+sdkPatch+"/middleware_v2_3rd:"+sdkPatch+"/tpu_sdk_libs:"+sdkPatch+":"+sdkPatch+"/opencv",
	)

	// Run through the shared timeout/output/memory/process-group controls
	// instead of CombinedOutput (which has no bounds or kill guarantees).
	out, err := executeCmdWithTimeout(cmd, 10)
	if err != nil {
		return nil, fmt.Errorf("cvimodel_tool failed: %v, output: %s", err, out)
	}

	return map[string]interface{}{
		"status": "available",
		"info":   out,
		"bin":    binPath,
	}, nil
}

func nativeProbeCvitek(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	result := make(map[string]interface{})

	// 1. Check VI (Video Input) - Try multiple vendor paths
	viPaths := []string{"/proc/cvitek/vi", "/proc/soph/vi", "/proc/vi"}
	for _, path := range viPaths {
		if data, err := os.ReadFile(path); err == nil {
			log.Printf("🔎 Probing %s...", path)
			result["vi_raw"] = strings.TrimSpace(string(data))
			result["sensor_bound"] = strings.Contains(string(data), "DevID") || strings.Contains(string(data), "bound")
			break
		}
	}
	if _, ok := result["sensor_bound"]; !ok {
		result["sensor_bound"] = false
		result["vi_error"] = "no VI proc file found"
	}

	// 2. Check MIPI-RX (Physical Interface)
	mipiPaths := []string{"/proc/cvitek/mipi-rx", "/proc/soph/mipi-rx", "/proc/mipi-rx"}
	for _, path := range mipiPaths {
		if data, err := os.ReadFile(path); err == nil {
			log.Printf("🔎 Probing %s...", path)
			result["mipi_raw"] = strings.TrimSpace(string(data))
			result["mipi_stable"] = strings.Contains(string(data), "stable") || strings.Contains(string(data), "OK") || strings.Contains(string(data), "YES")
			break
		}
	}

	// 3. Check TDL SDK / Native NPU Bins (v6.8.29 Dynamic Search)
	candidateBins := []string{"cvi_tdl_yolo", "sample_yolov8", "yolo_detect", "sensor_test"}
	foundBins := make(map[string]string)

	for _, b := range candidateBins {
		path := e.resolveBinaryPath(b)
		if path != "" {
			foundBins[b] = path
		}
	}

	if len(foundBins) > 0 {
		result["tdl_installed"] = true
		result["tdl_bins"] = foundBins
		log.Printf("🔎 Discovered Native SDK Bins: %v", foundBins)
	} else {
		result["tdl_installed"] = false
		log.Printf("⚠️ No native NPU binaries found (checked SDK paths & PATH).")
	}

	return result, nil
}

func nativeVisionSync(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	// Native implementation of vision truth loop (Search/Rescue + Vision Force)
	imagePath := paramString(params, "image_path", "/tmp/sync_frame.jpg")

	// 1. Capture Frame FIRST
	_, err := e.executeExternalSkill("capture_image", map[string]interface{}{"output_path": imagePath}, 30)
	if err != nil {
		return nil, fmt.Errorf("sync_truth capture failed: %v", err)
	}

	// 2. Run Analysis
	return e.callSkill("run_yolo", params, 90)
}

func nativeDummyVerify(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	log.Printf("🧪 [NATIVE] dummy_led_verify executed")
	return map[string]interface{}{
		"status":            "ok",
		"simulated":         true,
		"hardware_verified": false,
		"led_state":         "not-controlled",
		"message":           "dummy_led_verify is a software smoke-test stub; no LED hardware was accessed",
	}, nil
}

func nativeListModels(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	searchDirs := []string{"/root/models_for_benchmark", "/root/models", "."}
	found := []string{}
	for _, dir := range searchDirs {
		matches, _ := filepath.Glob(filepath.Join(dir, "*.cvimodel"))
		for _, m := range matches {
			if info, err := os.Stat(m); err == nil {
				found = append(found, fmt.Sprintf("%s (%d MB)", m, info.Size()/(1024*1024)))
			}
		}
	}
	return map[string]interface{}{"models": found}, nil
}

func validateADCChannel(channel string) error {
	if !regexp.MustCompile(`^[0-9]{1,2}$`).MatchString(channel) {
		return fmt.Errorf("invalid ADC channel: must be numeric")
	}
	n, err := strconv.Atoi(channel)
	if err != nil || n < 0 || n > 31 {
		return fmt.Errorf("invalid ADC channel: out of range 0..31")
	}
	return nil
}

func specialADCNodeExists() bool {
	if _, err := os.Stat("/sys/class/cvi-saradc/cvi-saradc0/device/cv_saradc"); err == nil {
		return true
	}
	return false
}

func (e *Engine) findADCPath(channel string) string {
	if validateADCChannel(channel) != nil {
		return ""
	}
	// Sophgo/LicheeRV Native Probing (v6.7.4)
	specialPaths := []string{
		"/sys/class/cvi-saradc/cvi-saradc0/device/cv_saradc",
		"/sys/devices/platform/soc/4410000.adc/cvi-adc/in_voltage" + channel + "_raw",
	}
	for _, p := range specialPaths {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}

	globs := []string{
		"/sys/class/cvi-adc/cvi-adc*/in_voltage" + channel + "_raw",
		"/sys/bus/iio/devices/iio:device*/in_voltage" + channel + "_raw",
		"/sys/class/adc/*/in_voltage" + channel + "_raw",
	}
	for _, g := range globs {
		matches, _ := filepath.Glob(g)
		if len(matches) > 0 {
			return matches[0]
		}
	}
	return "/sys/bus/iio/devices/iio:device0/in_voltage" + channel + "_raw" // Ultimate fallback
}

func nativeADCRead(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	channel := paramString(params, "channel", "0")
	if err := validateADCChannel(channel); err != nil {
		return nil, err
	}
	path := e.findADCPath(channel)
	if path == "" {
		return nil, fmt.Errorf("ADC channel %s could not be resolved to a safe device path", channel)
	}

	// Check if this is the special cvi-saradc device that requires the "Echo-Read" protocol
	if strings.Contains(path, "cv_saradc") {
		// Protocol: Open R/W -> Write Channel -> Sleep -> Read Value
		file, err := os.OpenFile(path, os.O_RDWR, 0)
		if err != nil {
			return nil, fmt.Errorf("ADC lock-in failed: could not open %s in R/W mode: %v", path, err)
		}
		defer file.Close()

		// Write channel (selection)
		if _, err := file.WriteString(channel + "\n"); err != nil {
			return nil, fmt.Errorf("ADC selection failed: could not write channel %s to %s: %v", channel, path, err)
		}

		// MANDATORY STABILIZATION DELAY (v6.7.5)
		// SARADC hardware needs time to switch mux and sample voltage
		time.Sleep(25 * time.Millisecond)

		// Seek back to start to read the result
		if _, err := file.Seek(0, 0); err != nil {
			return nil, fmt.Errorf("ADC read preparation failed: could not seek in %s: %v", path, err)
		}

		// Read the raw value
		data, err := io.ReadAll(file)
		if err != nil {
			return nil, fmt.Errorf("ADC fetch failed: could not read value from %s: %v", path, err)
		}

		val := strings.TrimSpace(string(data))
		return map[string]interface{}{
			"channel":  channel,
			"raw":      val,
			"path":     path,
			"protocol": "echo-read-locked",
		}, nil
	}

	// Standard IIO Fallback
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("failed to read ADC channel %s (probed %s): %v", channel, path, err)
	}

	val := strings.TrimSpace(string(data))
	return map[string]interface{}{
		"channel":  channel,
		"raw":      val,
		"path":     path,
		"protocol": "standard",
	}, nil
}

func nativePWMControl(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	channel := paramString(params, "channel", "0")
	duty := paramString(params, "duty", paramString(params, "duty_cycle", "500000")) // 50% of 1ms period
	period := paramString(params, "period", "1000000")                               // 1ms
	enable := paramString(params, "enable", "1")

	if !regexp.MustCompile(`^[0-9]{1,2}$`).MatchString(channel) {
		return nil, fmt.Errorf("invalid PWM channel: must be numeric")
	}
	chNum, err := strconv.Atoi(channel)
	if err != nil || chNum < 0 || chNum > 15 {
		return nil, fmt.Errorf("invalid PWM channel: out of range 0..15")
	}
	for name, val := range map[string]string{"period": period, "duty": duty, "enable": enable} {
		if !regexp.MustCompile(`^[0-9]{1,12}$`).MatchString(val) {
			return nil, fmt.Errorf("invalid PWM %s: must be numeric", name)
		}
	}
	if enable != "0" && enable != "1" {
		return nil, fmt.Errorf("invalid PWM enable: must be 0 or 1")
	}
	periodNum, _ := strconv.ParseUint(period, 10, 64)
	dutyNum, _ := strconv.ParseUint(duty, 10, 64)
	if dutyNum > periodNum {
		return nil, fmt.Errorf("PWM duty %d exceeds period %d", dutyNum, periodNum)
	}

	base := filepath.Join("/sys/class/pwm/pwmchip0", "pwm"+channel)
	// Ensure period is set first; surface real hardware write failures.
	if err := os.WriteFile(filepath.Join(base, "period"), []byte(period), 0644); err != nil {
		return nil, fmt.Errorf("PWM period write failed: %w", err)
	}
	if err := os.WriteFile(filepath.Join(base, "duty_cycle"), []byte(duty), 0644); err != nil {
		return nil, fmt.Errorf("PWM duty_cycle write failed: %w", err)
	}
	if err := os.WriteFile(filepath.Join(base, "enable"), []byte(enable), 0644); err != nil {
		return nil, fmt.Errorf("PWM enable write failed: %w", err)
	}

	return map[string]interface{}{
		"channel": channel,
		"period":  period,
		"duty":    duty,
		"enable":  enable,
		"status":  "ok",
	}, nil
}

func nativeListSkills(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	seen := map[string]bool{}
	names := []string{}
	for name := range nativeSkills {
		names = append(names, name)
		seen[name] = true
	}
	files, _ := os.ReadDir(SkillsDir)
	for _, f := range files {
		if f.IsDir() && !seen[f.Name()] {
			if _, err := os.Stat(filepath.Join(SkillsDir, f.Name(), "SKILL.md")); err == nil {
				names = append(names, f.Name())
			}
		}
	}
	sort.Strings(names)
	return map[string]interface{}{"skills": names, "count": len(names)}, nil
}

func nativeEditProgram(e *Engine, params map[string]interface{}) (map[string]interface{}, error) {
	if !e.Program.SelfImprovement.EvolveProgram {
		return nil, fmt.Errorf("evolve_program is disabled in program.yaml")
	}
	path, _ := params["path"].(string)
	content, _ := params["content"].(string)
	if path == "" || content == "" {
		return nil, fmt.Errorf("missing path or content")
	}
	absSkills, err := filepath.Abs(SkillsDir)
	if err != nil {
		return nil, fmt.Errorf("invalid skills dir: %v", err)
	}
	if resolved, err := filepath.EvalSymlinks(absSkills); err == nil {
		absSkills = resolved
	}
	absPath, err := filepath.Abs(path)
	if err != nil {
		return nil, fmt.Errorf("invalid path: %v", err)
	}
	parentResolved, err := filepath.EvalSymlinks(filepath.Dir(absPath))
	if err != nil {
		return nil, fmt.Errorf("edit_program: parent directory must exist: %v", err)
	}
	candidate := filepath.Join(parentResolved, filepath.Base(absPath))
	if !isPathWithin(absSkills, candidate) {
		return nil, fmt.Errorf("edit_program: path %s is outside skills directory %s", candidate, absSkills)
	}
	info, lerr := os.Lstat(candidate)
	if lerr != nil {
		return nil, fmt.Errorf("edit_program: target must exist as a regular non-symlink file: %v", lerr)
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return nil, fmt.Errorf("edit_program: target must be an existing regular non-symlink file")
	}
	// Safety: only allow certain file extensions
	allowed := false
	for _, ext := range []string{".md", ".sh", ".py", ".yaml"} {
		if strings.HasSuffix(candidate, ext) {
			allowed = true
			break
		}
	}
	if !allowed {
		return nil, fmt.Errorf("file type not allowed for editing: %s", candidate)
	}
	if err := writeFileAtomic(candidate, []byte(content), 0644); err != nil {
		return nil, err
	}
	return map[string]interface{}{"status": "success", "file": candidate}, nil
}

// ════════════════════════════════════════════════════════════════════════
// ENGINE
// ════════════════════════════════════════════════════════════════════════

type Engine struct {
	Program          ProgramConfig
	State            State
	shutdownFlag     int32
	skillCache       map[string]*SkillConfig
	skillMtime       map[string]time.Time // mtime of cached SKILL.md files
	lastCentroids    map[string]Point
	stateDirty       bool
	flushCounter     int
	flushInterval    int
	idleCount        int
	subAgentPIDs     map[int]string // pid → task file
	subAgentReserved int
	activeTasks      map[string]bool
	activeWG         sync.WaitGroup
	stateDir         string
	apiToken         string
	subAgent         bool
	mu               sync.Mutex
	skillMu          sync.Mutex
	fileMu           sync.Mutex
	journalMu        sync.Mutex
	saveMu           sync.Mutex
	actingHypothesis string // ID of hypothesis currently being researched
	workingShell     string // Validated path to busybox or sh
	startTime        time.Time
}

// commandMemoryLimitKB is the process-tree RSS limit applied to child commands
// in kilobytes (0 = off). It is enforced by a watchdog rather than RLIMIT_AS so
// dynamically linked interpreters keep their virtual address space mappings.
var commandMemoryLimitKB atomic.Int64

// taskRuntimeContext keeps step results local to a task so concurrently
// scheduled tasks never observe or overwrite each other's saved variables.
type taskRuntimeContext struct {
	taskID string
	vars   map[string]map[string]interface{}
}

func newTaskRuntimeContext(taskID string) *taskRuntimeContext {
	return &taskRuntimeContext{taskID: taskID, vars: make(map[string]map[string]interface{})}
}

func isPathWithin(base, candidate string) bool {
	if base == "" || candidate == "" {
		return false
	}
	rel, err := filepath.Rel(filepath.Clean(base), filepath.Clean(candidate))
	if err != nil {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) && !filepath.IsAbs(rel)
}

func writeFileAtomic(path string, data []byte, perm os.FileMode) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".tmp-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			os.Remove(tmpName)
		}
	}()
	if err := tmp.Chmod(perm); err != nil {
		tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func decodeYAMLStrict(data []byte, out interface{}) error {
	dec := yaml.NewDecoder(bytes.NewReader(data))
	dec.KnownFields(true)
	if err := dec.Decode(out); err != nil {
		return err
	}
	return nil
}

func findWorkingShell() string {
	// Priority order: LicheeRV standard BusyBox, then system sh
	candidates := []string{"/bin/busybox", "/usr/bin/busybox", "/bin/sh", "sh"}
	for _, c := range candidates {
		var cmd *exec.Cmd
		if strings.Contains(c, "busybox") {
			cmd = exec.Command(c, "sh", "-c", "echo OK")
		} else {
			cmd = exec.Command(c, "-c", "echo OK")
		}

		if out, err := cmd.CombinedOutput(); err == nil && strings.TrimSpace(string(out)) == "OK" {
			return c
		}
	}
	return "sh" // Final fallback
}

func NewEngine() *Engine {
	e := &Engine{
		skillCache:    make(map[string]*SkillConfig),
		skillMtime:    make(map[string]time.Time),
		lastCentroids: make(map[string]Point),
		flushInterval: DefaultFlushInterval,
		subAgentPIDs:  make(map[int]string),
		activeTasks:   make(map[string]bool),
		subAgent:      isSubAgent(),
		workingShell:  findWorkingShell(),
		startTime:     time.Now(),
	}
	e.loadEnv()
	e.loadProgram()
	e.resolveStateDir()
	e.loadState()
	e.configureRuntime()

	// Binary-Relative Discovery (Source of Truth)
	exePath, _ := os.Executable()
	exeDir := filepath.Dir(exePath)

	// Priority 1: Relative to binary
	if info, err := os.Stat(filepath.Join(exeDir, "skills")); err == nil && info.IsDir() {
		SkillsDir = filepath.Join(exeDir, "skills")
	} else if _, err := os.Stat(SkillsDir); err != nil {
		paths := []string{"skills", "/root/skills", "/usr/share/nora/skills"}
		for _, p := range paths {
			if info, err := os.Stat(p); err == nil && info.IsDir() {
				SkillsDir, _ = filepath.Abs(p)
				break
			}
		}
	}

	if info, err := os.Stat(filepath.Join(exeDir, "tasks")); err == nil && info.IsDir() {
		TasksDir = filepath.Join(exeDir, "tasks")
	} else if _, err := os.Stat(TasksDir); err != nil {
		paths := []string{"tasks", "/root/tasks"}
		for _, p := range paths {
			if info, err := os.Stat(p); err == nil && info.IsDir() {
				TasksDir, _ = filepath.Abs(p)
				break
			}
		}
	}

	// Ensure directories exist
	if err := os.MkdirAll(TasksDir, 0755); err != nil {
		log.Printf("⚠️ tasks dir %s not writable: %v", TasksDir, err)
	}
	if err := os.MkdirAll(SkillsDir, 0755); err != nil {
		log.Printf("⚠️ skills dir %s not writable: %v", SkillsDir, err)
	}
	if err := os.MkdirAll(filepath.Dir(e.Program.Experiments.ArchivePath), 0755); err != nil {
		log.Printf("⚠️ archive dir not writable: %v", err)
	}
	if err := os.MkdirAll(e.Program.SubAgents.ResultDir, 0755); err != nil {
		log.Printf("⚠️ subagent result dir not writable: %v", err)
	}

	// ═══ Structured Boot Fingerprint (v6.8.30) ═══
	log.Printf("═══ nano-os-agent v%s ═══", AgentVersion)
	log.Printf("   Build:  %s", BuildTimestamp)
	if e.workingShell != "" {
		log.Printf("   Shell:  %s", e.workingShell)
	} else {
		log.Printf("⚠️  Shell:  FAILED — using system default sh")
		e.workingShell = "sh"
	}

	e.checkVideoDevs()
	e.checkMemoryResource()
	e.checkSensorConfig()
	log.Printf("   Board: %s (%s) | RAM: %dMB | MemLimit: %dMB",
		e.Program.Metadata.Board, e.Program.Metadata.SoC,
		e.Program.Metadata.RAMMB, e.Program.Constraints.MaxMemoryMB)
	log.Printf("   Tasks dir: %s", TasksDir)
	log.Printf("   Skills dir: %s", SkillsDir)
	log.Printf("   State dir: %s", e.stateDir)
	log.Printf("   Journal:   %s", e.Program.Experiments.JournalPath)

	// Diagnostic: Count and conditionally reset tasks
	taskFiles, _ := os.ReadDir(TasksDir)
	log.Printf("   Task files found: %d", len(taskFiles))
	if ResetTaskStatuses && !e.subAgent {
		e.resetTaskStatuses(taskFiles)
	}
	log.Printf("   Hypotheses: %d", len(e.Program.ResearchAgenda.Hypotheses))
	return e
}

func (e *Engine) resolveStateDir() {
	if e.stateDir != "" {
		return
	}
	dir := strings.TrimSpace(os.Getenv("NORA_STATE_DIR"))
	if dir == "" {
		dir = "."
	}
	if abs, err := filepath.Abs(dir); err == nil {
		dir = abs
	}
	e.stateDir = filepath.Clean(dir)
}

// configureRuntime applies defaults, env precedence, and initializes maps.
func (e *Engine) configureRuntime() {
	e.resolveStateDir()
	if e.Program.Loop.ContextWindow <= 0 {
		e.Program.Loop.ContextWindow = DefaultContextWindow
	}
	if e.Program.Constraints.MaxMemoryMB <= 0 {
		e.Program.Constraints.MaxMemoryMB = 64
	}
	commandMemoryLimitKB.Store(int64(e.Program.Constraints.MaxMemoryMB) * 1024)
	if e.Program.Constraints.MaxTimeout <= 0 {
		e.Program.Constraints.MaxTimeout = DefaultMaxTimeoutSeconds
	}
	if e.Program.Loop.PollInterval <= 0 {
		e.Program.Loop.PollInterval = 5
	}
	if e.Program.Loop.MaxConcurrentTasks <= 0 {
		e.Program.Loop.MaxConcurrentTasks = DefaultMaxConcurrentTasks
	}
	journal := strings.TrimSpace(os.Getenv("NORA_EVIDENCE_JOURNAL"))
	if journal != "" {
		e.Program.Experiments.JournalPath = journal
	}
	if e.Program.Experiments.JournalPath == "" {
		e.Program.Experiments.JournalPath = "experiments.jsonl"
	}
	if !filepath.IsAbs(e.Program.Experiments.JournalPath) {
		e.Program.Experiments.JournalPath = filepath.Join(e.stateDir, e.Program.Experiments.JournalPath)
	}
	if e.Program.Experiments.ArchivePath == "" {
		e.Program.Experiments.ArchivePath = filepath.Join(filepath.Dir(e.Program.Experiments.JournalPath), "experiments.archive.jsonl")
	} else if !filepath.IsAbs(e.Program.Experiments.ArchivePath) {
		e.Program.Experiments.ArchivePath = filepath.Join(e.stateDir, e.Program.Experiments.ArchivePath)
	}
	if e.Program.Experiments.ArchiveInterval <= 0 {
		e.Program.Experiments.ArchiveInterval = 10
	}
	if e.Program.Experiments.MaxJournalEntries <= 0 {
		e.Program.Experiments.MaxJournalEntries = 1000
	}
	if e.Program.Experiments.MaxArchiveEntries <= 0 {
		e.Program.Experiments.MaxArchiveEntries = 5000
	}
	if e.Program.Experiments.KeepPolicy == "" {
		e.Program.Experiments.KeepPolicy = "both"
	}
	if e.Program.SubAgents.ResultDir == "" {
		e.Program.SubAgents.ResultDir = filepath.Join(e.stateDir, "subagent_results")
	}
	if e.Program.SubAgents.MaxConcurrent <= 0 {
		e.Program.SubAgents.MaxConcurrent = 2
	}
	if e.Program.Loop.MetricsEveryN <= 0 {
		e.Program.Loop.MetricsEveryN = 3
	}
	if e.State.SkillResults == nil {
		e.State.SkillResults = make(map[string]interface{})
	}
	if e.State.History == nil {
		e.State.History = make([]string, 0)
	}
	if e.State.Metrics == nil {
		e.State.Metrics = make(map[string]string)
	}
	if e.State.RecentFailures == nil {
		e.State.RecentFailures = make([]string, 0)
	}
	if e.State.TaskStatuses == nil {
		e.State.TaskStatuses = make(map[string]string)
	}
	if err := os.MkdirAll(e.stateDir, 0755); err != nil {
		log.Printf("⚠️ state dir %s not writable: %v", e.stateDir, err)
	}
}

// resetTaskStatuses resets only transient states (running/partial/blocked),
// never completed/failed/skipped, and never touches nested YAML fields.
func (e *Engine) resetTaskStatuses(taskFiles []os.DirEntry) {
	resetSet := map[string]bool{"running": true, "partial": true, "blocked": true}
	for _, f := range taskFiles {
		if !strings.HasSuffix(f.Name(), ".yaml") && !strings.HasSuffix(f.Name(), ".yml") {
			continue
		}
		path := filepath.Join(TasksDir, f.Name())
		data, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		tasks, err := decodeTasksFile(data)
		if err != nil {
			log.Printf("⚠️ task file %s rejected: %v", f.Name(), err)
			continue
		}
		changedAny := false
		for i := range tasks {
			t := &tasks[i]
			status := t.Status
			key := taskStatusKey(path, t.ID)
			if sidecar, ok := e.sidecarTaskStatus(key); ok {
				status = sidecar
			}
			if !resetSet[status] {
				continue
			}
			changedAny = true
			// Prefer updating the YAML file; fall back to sidecar for read-only trees.
			if err := updateTaskStatusFile(path, t.ID, "pending"); err == nil {
				e.clearSidecarTaskStatus(key)
				log.Printf("     - %s [%s] → pending [RESET]", f.Name(), t.ID)
			} else {
				e.setSidecarTaskStatus(key, "pending")
				log.Printf("     - %s [%s] → pending [SIDECAR] (%v)", f.Name(), t.ID, err)
			}
		}
		if changedAny {
			e.saveState()
		}
	}
	// Reset any remaining sidecar entries in transient states.
	e.mu.Lock()
	needSave := false
	for key, status := range e.State.TaskStatuses {
		if resetSet[status] {
			e.State.TaskStatuses[key] = "pending"
			needSave = true
		}
	}
	e.mu.Unlock()
	if needSave {
		e.saveState()
	}
}

func taskStatusKey(path, id string) string {
	return filepath.Base(filepath.Clean(path)) + "::" + id
}

func (e *Engine) sidecarTaskStatus(key string) (string, bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.State.TaskStatuses == nil {
		return "", false
	}
	v, ok := e.State.TaskStatuses[key]
	return v, ok && v != ""
}

func (e *Engine) setSidecarTaskStatus(key, status string) {
	e.mu.Lock()
	if e.State.TaskStatuses == nil {
		e.State.TaskStatuses = make(map[string]string)
	}
	e.State.TaskStatuses[key] = status
	e.mu.Unlock()
}

func (e *Engine) clearSidecarTaskStatus(key string) {
	e.mu.Lock()
	if e.State.TaskStatuses != nil {
		delete(e.State.TaskStatuses, key)
	}
	e.mu.Unlock()
}

func (e *Engine) effectiveTaskStatus(path, id, yamlStatus string) string {
	if status, ok := e.sidecarTaskStatus(taskStatusKey(path, id)); ok {
		return status
	}
	return yamlStatus
}

// ── Loading / Saving ────────────────────────────────────────────────

func (e *Engine) loadEnv() {

	for _, p := range []string{".env", "/root/.env"} {
		if err := parseEnvFile(p); err == nil {
			return
		}
	}
}

func parseEnvFile(path string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 0), 4096)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		parts := strings.SplitN(line, "=", 2)
		if len(parts) != 2 {
			continue
		}
		key := strings.TrimSpace(parts[0])
		value := strings.TrimSpace(parts[1])
		if !isAllowedDotEnvKey(key) {
			continue
		}
		if strings.ContainsAny(value, "\n\r\x00") {
			continue
		}
		if len(value) >= 2 {
			if (value[0] == '"' && value[len(value)-1] == '"') ||
				(value[0] == '\'' && value[len(value)-1] == '\'') {
				value = value[1 : len(value)-1]
			}
		}
		os.Setenv(key, value)
	}
	return scanner.Err()
}

func applyProgramFallback(e *Engine) {
	e.Program = ProgramConfig{}
	e.Program.Metadata.Name = "default-agent"
	e.Program.Metadata.Version = AgentVersion
	e.Program.Constraints.MaxMemoryMB = 64
	e.Program.Constraints.MaxTimeout = DefaultMaxTimeoutSeconds
	e.Program.Loop.NeverStop = true
	e.Program.Loop.PollInterval = 5
}

func parseProgramConfig(data []byte) (ProgramConfig, error) {
	var cfg ProgramConfig
	if err := decodeYAMLStrict(data, &cfg); err != nil {
		return ProgramConfig{}, err
	}
	if cfg.Constraints.MaxMemoryMB <= 0 {
		cfg.Constraints.MaxMemoryMB = 64
	}
	return cfg, nil
}

func (e *Engine) loadProgramFile(path string) error {
	data, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			log.Printf("⚠️ %s missing, loading minimal fallback: %v", path, err)
			applyProgramFallback(e)
			return nil
		}
		return fmt.Errorf("read %s: %w", path, err)
	}
	cfg, err := parseProgramConfig(data)
	if err != nil {
		return fmt.Errorf("strict parse of %s failed: %w", path, err)
	}
	e.Program = cfg
	return nil
}

func (e *Engine) loadProgram() {
	// Malformed or unknown-key configurations must fail closed: silently
	// falling back would drop constraints.readonly/requires_approval and max
	// timeout/memory limits. Only a missing file keeps the minimal fallback.
	if err := e.loadProgramFile("program.yaml"); err != nil {
		log.Fatalf("❌ program.yaml refused (constraints/permissions cannot be dropped): %v", err)
	}
}

func (e *Engine) stateFilePath() string {
	if e.stateDir == "" {
		e.resolveStateDir()
	}
	return filepath.Join(e.stateDir, "state.json")
}

func (e *Engine) loadState() {
	data, err := os.ReadFile(e.stateFilePath())
	if err != nil {
		e.State = State{
			Metrics: make(map[string]string), History: []string{},
			SkillResults: make(map[string]interface{}), RecentFailures: []string{},
			TaskStatuses: make(map[string]string),
		}
		return
	}
	if err := json.Unmarshal(data, &e.State); err != nil {
		log.Printf("⚠️ state.json corrupt, starting fresh: %v", err)
		e.State = State{
			Metrics: make(map[string]string), History: []string{},
			SkillResults: make(map[string]interface{}), RecentFailures: []string{},
			TaskStatuses: make(map[string]string),
		}
	}
	if e.State.SkillResults == nil {
		e.State.SkillResults = make(map[string]interface{})
	}
	if e.State.Metrics == nil {
		e.State.Metrics = make(map[string]string)
	}
	if e.State.History == nil {
		e.State.History = make([]string, 0)
	}
	if e.State.RecentFailures == nil {
		e.State.RecentFailures = make([]string, 0)
	}
	if e.State.TaskStatuses == nil {
		e.State.TaskStatuses = make(map[string]string)
	}
}

func (e *Engine) saveState() {
	e.saveMu.Lock()
	defer e.saveMu.Unlock()
	e.mu.Lock()
	data, err := json.MarshalIndent(e.State, "", "  ")
	e.stateDirty = false
	e.flushCounter = 0
	e.mu.Unlock()
	if err != nil {
		log.Printf("⚠️ marshal state: %v", err)
		return
	}
	path := e.stateFilePath()
	if err := writeFileAtomic(path, data, 0644); err != nil {
		log.Printf("⚠️ write state %s: %v", path, err)
	}
}

func (e *Engine) markStateDirty() {
	e.mu.Lock()
	e.stateDirty = true
	e.mu.Unlock()
}

func (e *Engine) isStateDirty() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.stateDirty
}

func (e *Engine) flushStateIfNeeded() {
	e.mu.Lock()
	if !e.stateDirty {
		e.mu.Unlock()
		return
	}
	e.flushCounter++
	should := e.flushCounter >= e.flushInterval
	e.mu.Unlock()
	if should {
		e.saveState()
	}
}

func sanitizeTSVField(s string) string {
	return strings.Map(func(r rune) rune {
		switch r {
		case '\t', '\n', '\r':
			return ' '
		}
		return r
	}, s)
}

func (e *Engine) appendResult(taskID, stepID, status, description string) {
	e.fileMu.Lock()
	defer e.fileMu.Unlock()
	path := filepath.Join(e.stateDir, "results.tsv")
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("⚠️ write results %s: %v", path, err)
		return
	}
	defer f.Close()
	ts := time.Now().Format("15:04:05")
	line := fmt.Sprintf("%s\t%s\t%s\t%s\t%s\n", ts,
		sanitizeTSVField(taskID), sanitizeTSVField(stepID),
		sanitizeTSVField(status), sanitizeTSVField(description))
	if _, err := f.WriteString(line); err != nil {
		log.Printf("⚠️ append results %s: %v", path, err)
	}
}

// writeHeartbeat writes a lightweight status file for external monitoring (v6.8.30)
func (e *Engine) writeHeartbeat(lastTaskID string) {
	e.mu.Lock()
	iter := e.State.Iteration
	e.mu.Unlock()
	payload := map[string]interface{}{
		"pid":       os.Getpid(),
		"version":   AgentVersion,
		"iteration": iter,
		"last_task": lastTaskID,
		"uptime_s":  int(time.Since(e.startTime).Seconds()),
		"ts":        time.Now().Format(time.RFC3339),
	}
	data, err := json.Marshal(payload)
	if err != nil {
		log.Printf("⚠️ marshal heartbeat: %v", err)
		return
	}
	path := filepath.Join(e.stateDir, "heartbeat.json")
	e.fileMu.Lock()
	defer e.fileMu.Unlock()
	if err := os.WriteFile(path, append(data, '\n'), 0644); err != nil {
		log.Printf("⚠️ write heartbeat %s: %v", path, err)
	}
}

// ════════════════════════════════════════════════════════════════════════
// EXPERIMENT JOURNAL — the core autoresearch innovation
// ════════════════════════════════════════════════════════════════════════
// Every task execution is wrapped in a before/after metrics snapshot.
// Results are written to append-only JSONL (fast, no overwrites).
// Periodically archived to SD card for persistence across reboots.

func (e *Engine) snapshotMetrics() map[string]string {
	snap := make(map[string]string)
	e.mu.Lock()
	for k, v := range e.State.Metrics {
		snap[k] = v
	}
	e.mu.Unlock()
	return snap
}

func trimJSONLLocked(path string, maxEntries int) {
	if maxEntries <= 0 {
		return
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return
	}
	var lines []string
	for _, line := range strings.Split(string(data), "\n") {
		if strings.TrimSpace(line) != "" {
			lines = append(lines, line)
		}
	}
	if len(lines) <= maxEntries {
		return
	}
	lines = lines[len(lines)-maxEntries:]
	if err := writeFileAtomic(path, []byte(strings.Join(lines, "\n")+"\n"), 0644); err != nil {
		log.Printf("⚠️ trim journal %s: %v", path, err)
	}
}

func (e *Engine) appendExperiment(entry ExperimentEntry) {
	data, err := json.Marshal(entry)
	if err != nil {
		log.Printf("⚠️ marshal experiment: %v", err)
		return
	}
	data = append(data, '\n')

	journalMu := &e.journalMu
	journalMu.Lock()
	path := e.Program.Experiments.JournalPath
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		log.Printf("⚠️ journal dir: %v", err)
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("⚠️ journal write %s: %v", path, err)
	} else {
		if _, werr := f.Write(data); werr != nil {
			log.Printf("⚠️ journal append %s: %v", path, werr)
		}
		if cerr := f.Close(); cerr != nil {
			log.Printf("⚠️ journal close %s: %v", path, cerr)
		}
	}
	if e.Program.Experiments.MaxJournalEntries > 0 {
		trimJSONLLocked(path, e.Program.Experiments.MaxJournalEntries)
	}
	journalMu.Unlock()

	// Periodic archive to SD card
	e.mu.Lock()
	num := e.State.ExperimentNum
	e.mu.Unlock()

	if num > 0 && e.Program.Experiments.ArchiveInterval > 0 &&
		num%e.Program.Experiments.ArchiveInterval == 0 {
		e.archiveExperiments()
	}
}

func (e *Engine) archiveExperiments() {
	e.journalMu.Lock()
	defer e.journalMu.Unlock()
	policy := strings.ToLower(strings.TrimSpace(e.Program.Experiments.KeepPolicy))
	if policy == "journal" {
		return
	}
	journalPath := e.Program.Experiments.JournalPath
	archivePath := e.Program.Experiments.ArchivePath
	if journalPath == "" || archivePath == "" {
		return
	}
	srcData, err := os.ReadFile(journalPath)
	if err != nil {
		if !os.IsNotExist(err) {
			log.Printf("⚠️ archive read journal %s: %v", journalPath, err)
		}
		return
	}
	if len(bytes.TrimSpace(srcData)) == 0 {
		return
	}
	archiveData, _ := os.ReadFile(archivePath)
	existing := make(map[string]bool)
	for _, line := range strings.Split(string(archiveData), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed != "" {
			existing[trimmed] = true
		}
	}
	var missing []string
	bytesAdded := 0
	for _, line := range strings.Split(string(srcData), "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || existing[trimmed] {
			continue
		}
		existing[trimmed] = true
		missing = append(missing, trimmed)
		bytesAdded += len(trimmed) + 1
	}
	if len(missing) > 0 {
		if err := os.MkdirAll(filepath.Dir(archivePath), 0755); err != nil {
			log.Printf("⚠️ archive dir: %v", err)
			return
		}
		f, err := os.OpenFile(archivePath, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
		if err != nil {
			log.Printf("⚠️ archive write failed: %v", err)
			return
		}
		if _, werr := f.Write([]byte(strings.Join(missing, "\n") + "\n")); werr != nil {
			log.Printf("⚠️ archive append failed: %v", werr)
		}
		f.Close()
		log.Printf("💾 Archived %d entries (%d bytes) to %s", len(missing), bytesAdded, archivePath)
	}
	if e.Program.Experiments.MaxArchiveEntries > 0 {
		trimJSONLLocked(archivePath, e.Program.Experiments.MaxArchiveEntries)
	}
	if policy == "archive" {
		if err := writeFileAtomic(journalPath, []byte{}, 0644); err != nil {
			log.Printf("⚠️ archive truncate journal %s: %v", journalPath, err)
		}
	}
}

func (e *Engine) loadRecentExperiments(n int) []ExperimentEntry {
	e.journalMu.Lock()
	defer e.journalMu.Unlock()
	var entries []ExperimentEntry
	seen := make(map[string]bool)
	for _, path := range []string{e.Program.Experiments.ArchivePath, e.Program.Experiments.JournalPath} {
		data, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		for _, line := range strings.Split(string(data), "\n") {
			trimmed := strings.TrimSpace(line)
			if trimmed == "" || seen[trimmed] {
				continue
			}
			seen[trimmed] = true
			var entry ExperimentEntry
			if err := json.Unmarshal([]byte(trimmed), &entry); err == nil {
				entries = append(entries, entry)
			}
		}
	}
	if n > 0 && len(entries) > n {
		entries = entries[len(entries)-n:]
	}
	return entries
}

func (e *Engine) scoreExperiment(before, after map[string]string) string {
	improved := 0
	degraded := 0
	for key, afterVal := range after {
		beforeVal, ok := before[key]
		if !ok || afterVal == beforeVal {
			continue
		}
		// Simple heuristic: if value changed from "error"/"false" to something else → improved
		if beforeVal == "error" && afterVal != "error" {
			improved++
		} else if afterVal == "error" && beforeVal != "error" {
			degraded++
		} else if beforeVal == "false" && afterVal == "true" {
			improved++
		} else if beforeVal == "true" && afterVal == "false" {
			degraded++
		} else {
			// Try numeric comparison
			bNum, bErr := strconv.ParseFloat(beforeVal, 64)
			aNum, aErr := strconv.ParseFloat(afterVal, 64)
			if bErr == nil && aErr == nil && aNum > bNum {
				improved++
			} else if bErr == nil && aErr == nil && aNum < bNum {
				degraded++
			}
		}
	}
	if improved > 0 && degraded == 0 {
		return "keep"
	}
	if degraded > improved {
		return "discard"
	}
	if improved > 0 {
		return "partial"
	}
	return "neutral"
}

// ════════════════════════════════════════════════════════════════════════
// RESEARCH AGENDA — hypothesis-driven exploration
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) pickNextHypothesis() *Hypothesis {
	e.mu.Lock()
	defer e.mu.Unlock()

	if e.actingHypothesis != "" {
		return nil
	}

	count := len(e.Program.ResearchAgenda.Hypotheses)
	if count == 0 {
		return nil
	}

	// Try hypotheses in a rotating sequence starting from LastTestedIdx
	for i := 0; i < count; i++ {
		idx := (e.State.LastTestedIdx + 1 + i) % count
		h := &e.Program.ResearchAgenda.Hypotheses[idx]
		if h.Status == "pending" || h.Status == "untested" || h.Status == "" {
			e.State.LastTestedIdx = idx
			return h
		}
	}
	return nil
}

func (e *Engine) updateHypothesisStatus(id, status string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for i := range e.Program.ResearchAgenda.Hypotheses {
		if e.Program.ResearchAgenda.Hypotheses[i].ID == id {
			e.Program.ResearchAgenda.Hypotheses[i].Status = status
			log.Printf("🔬 Hypothesis %s → %s", id, status)
			break
		}
	}
}

// ════════════════════════════════════════════════════════════════════════
// SUB-AGENT SPAWNER
// ════════════════════════════════════════════════════════════════════════
// Sub-agents run a single task file, write results to a JSON file, exit.
// Parent polls for result files and collects them.

func (e *Engine) spawnSubAgent(taskFile string, taskIDs ...string) error {
	taskID := ""
	if len(taskIDs) > 0 {
		taskID = strings.TrimSpace(taskIDs[0])
	}
	return e.spawnSubAgentWith(taskFile, taskID, func(cmd *exec.Cmd) error {
		return cmd.Start()
	})
}

func (e *Engine) spawnSubAgentWith(taskFile, taskID string, start func(*exec.Cmd) error) error {
	maxConcurrent := e.Program.SubAgents.MaxConcurrent
	if maxConcurrent <= 0 {
		maxConcurrent = 2
	}
	e.mu.Lock()
	activeCount := len(e.subAgentPIDs) + e.subAgentReserved
	if activeCount >= maxConcurrent {
		e.mu.Unlock()
		return fmt.Errorf("max sub-agents (%d) reached", maxConcurrent)
	}
	// Reserve the slot before cmd.Start so concurrent callers cannot all pass
	// the count check and exceed max_concurrent.
	e.subAgentReserved++
	e.mu.Unlock()
	reserved := true
	releaseReservation := func() {
		if !reserved {
			return
		}
		e.mu.Lock()
		if e.subAgentReserved > 0 {
			e.subAgentReserved--
		}
		e.mu.Unlock()
		reserved = false
	}
	defer releaseReservation()

	resultFile := filepath.Join(e.Program.SubAgents.ResultDir,
		fmt.Sprintf("result_%d.json", time.Now().UnixNano()))
	if err := os.MkdirAll(e.Program.SubAgents.ResultDir, 0755); err != nil {
		return fmt.Errorf("sub-agent result dir: %v", err)
	}

	// Re-exec ourselves with --sub-agent flag
	selfPath, _ := os.Executable()
	if selfPath == "" {
		selfPath = "./nano-os-agent"
	}

	args := []string{"--sub-agent", "--task", taskFile, "--task-id", taskID, "--result", resultFile}
	cmd := exec.Command(selfPath, args...)
	cmd.Env = scrubSecretEnv(os.Environ())
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	if start == nil {
		start = func(cmd *exec.Cmd) error { return cmd.Start() }
	}
	if err := start(cmd); err != nil {
		return fmt.Errorf("sub-agent spawn failed: %v", err)
	}
	if cmd.Process == nil {
		return fmt.Errorf("sub-agent spawn failed: process was not started")
	}

	pid := cmd.Process.Pid
	e.mu.Lock()
	if e.subAgentPIDs == nil {
		e.subAgentPIDs = make(map[int]string)
	}
	e.subAgentPIDs[pid] = resultFile
	if e.subAgentReserved > 0 {
		e.subAgentReserved--
	}
	e.mu.Unlock()
	reserved = false

	log.Printf("🔀 Spawned sub-agent PID %d for %s → %s", pid, taskFile, resultFile)

	// Monitor in background
	go func() {
		timeout := time.Duration(e.Program.SubAgents.TimeoutSeconds) * time.Second
		if timeout <= 0 {
			timeout = 120 * time.Second
		}
		done := make(chan error, 1)
		go func() { done <- cmd.Wait() }()

		select {
		case err := <-done:
			if err != nil {
				log.Printf("⚠️ Sub-agent PID %d exited: %v", pid, err)
			} else {
				log.Printf("✅ Sub-agent PID %d completed", pid)
			}
		case <-time.After(timeout):
			log.Printf("⏰ Sub-agent PID %d timed out, killing", pid)
			syscall.Kill(-pid, syscall.SIGKILL)
			<-done
		}
		e.mu.Lock()
		delete(e.subAgentPIDs, pid)
		e.mu.Unlock()
		e.collectSubAgentResult(resultFile)
	}()

	return nil
}

func (e *Engine) collectSubAgentResult(resultFile string) {
	data, err := os.ReadFile(resultFile)
	if err != nil {
		return
	}
	var result map[string]interface{}
	if err := json.Unmarshal(data, &result); err != nil {
		return
	}
	log.Printf("📬 Collected sub-agent result from %s: verdict=%v",
		resultFile, result["verdict"])
	os.Remove(resultFile)
}

// ════════════════════════════════════════════════════════════════════════
// MCP SERVER
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) startMCPServer() error {
	addr, token, err := resolveMCPListenConfig()
	if err != nil {
		return err
	}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("MCP listen failed on %s: %w", addr, err)
	}
	e.mu.Lock()
	e.apiToken = token
	e.mu.Unlock()
	log.Printf("🔌 MCP server listening on %s (auth=%v)", addr, token != "")
	go e.serveMCPListener(listener, MaxMCPConnections)
	return nil
}

func (e *Engine) serveMCPListener(listener net.Listener, maxConns int) {
	if maxConns <= 0 {
		maxConns = MaxMCPConnections
	}
	sem := make(chan struct{}, maxConns)
	for {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		select {
		case sem <- struct{}{}:
			go func(c net.Conn) {
				defer func() { <-sem }()
				e.handleMCPConnection(c)
			}(conn)
		default:
			conn.Close()
		}
	}
}

func (e *Engine) StartMCPServer() {
	if err := e.startMCPServer(); err != nil {
		log.Fatalf("❌ MCP server refused to start: %v", err)
	}
}

// readJSONMessage reads one bounded JSON object from r, supporting both
// newline-delimited and concatenated JSON-RPC messages.
func readJSONMessage(r *bufio.Reader, maxBytes int) ([]byte, error) {
	var buf []byte
	depth := 0
	inString := false
	escaped := false
	started := false
	for {
		b, err := r.ReadByte()
		if err != nil {
			if err == io.EOF && len(buf) > 0 && started && depth == 0 {
				return buf, nil
			}
			return nil, err
		}
		if !started {
			if b == ' ' || b == '\t' || b == '\r' || b == '\n' {
				continue
			}
			if b != '{' && b != '[' {
				return nil, fmt.Errorf("invalid json message")
			}
			started = true
		}
		if len(buf) >= maxBytes {
			return nil, fmt.Errorf("json request exceeds %d bytes", maxBytes)
		}
		buf = append(buf, b)
		if inString {
			if escaped {
				escaped = false
			} else if b == '\\' {
				escaped = true
			} else if b == '"' {
				inString = false
			}
			continue
		}
		switch b {
		case '"':
			inString = true
		case '{', '[':
			depth++
		case '}', ']':
			depth--
			if depth == 0 {
				return buf, nil
			}
		}
	}
}

var mcpPreAuthTimeout = 10 * time.Second

const (
	mcpIdleTimeout          = 10 * time.Minute
	mcpAuthErrorWriteWindow = 2 * time.Second
)

func (e *Engine) handleMCPConnection(conn net.Conn) {
	defer conn.Close()
	defer func() {
		if r := recover(); r != nil {
			log.Printf("⚠️ MCP connection panic recovered: %v", r)
		}
	}()
	// Pre-auth slowloris protection: allow only a short window to deliver the
	// first message (which carries the token), not the full interactive idle
	// timeout. After successful auth/response the idle deadline is extended.
	conn.SetReadDeadline(time.Now().Add(mcpPreAuthTimeout))

	reader := bufio.NewReaderSize(conn, 4096)
	encoder := json.NewEncoder(conn)
	for {
		msg, err := readJSONMessage(reader, MaxMCPRequestBytes)
		if err != nil {
			if err != io.EOF {
				log.Printf("⚠️ MCP connection error: %v", err)
			}
			return
		}
		var req MCPRequest
		if err := json.Unmarshal(msg, &req); err != nil {
			log.Printf("⚠️ MCP invalid json: %v", err)
			return
		}
		resp := e.handleMCPRequest(&req)
		if resp.Error != nil && resp.Error.Code == -32001 {
			// Unauthorized connections are closed immediately after the error
			// instead of retaining a long interactive deadline and slot.
			conn.SetWriteDeadline(time.Now().Add(mcpAuthErrorWriteWindow))
			_ = encoder.Encode(resp)
			return
		}
		// Reset deadline on interaction
		conn.SetDeadline(time.Now().Add(mcpIdleTimeout))
		if err := encoder.Encode(resp); err != nil {
			log.Printf("⚠️ MCP encode error: %v", err)
			return
		}
	}
}

func (e *Engine) handleMCPRequest(req *MCPRequest) (resp MCPResponse) {
	resp = MCPResponse{JSONRPC: "2.0", ID: req.ID}
	defer func() {
		if r := recover(); r != nil {
			log.Printf("⚠️ MCP request panic recovered: %v", r)
			resp = MCPResponse{
				JSONRPC: "2.0",
				ID:      req.ID,
				Error:   &MCPError{Code: -32603, Message: fmt.Sprintf("internal error: %v", r)},
			}
		}
	}()

	if want := e.authToken(); want != "" && !constantTimeTokenMatch(req.Token, want) {
		resp.Error = &MCPError{Code: -32001, Message: "unauthorized: missing or invalid NORA_API_TOKEN"}
		return resp
	}

	switch req.Method {
	case "initialize":
		resp.Result = map[string]interface{}{
			"protocolVersion": "2024-11-05",
			"capabilities": map[string]interface{}{
				"tools":     map[string]interface{}{"listChanged": true},
				"resources": map[string]interface{}{"listChanged": true},
			},
			"serverInfo": map[string]interface{}{
				"name": "nano-os-agent", "version": AgentVersion,
			},
		}
	case "notifications/initialized":
		resp.Result = map[string]interface{}{}
	case "tools/list":
		resp.Result = map[string]interface{}{"tools": e.getMCPTools()}
	case "tools/call":
		var params MCPToolCallParams
		if err := json.Unmarshal(req.Params, &params); err != nil {
			resp.Error = &MCPError{Code: -32602, Message: "invalid params"}
			break
		}
		result, mcpErr := e.executeMCPTool(params.Name, params.Arguments)
		if mcpErr != nil {
			resp.Result = map[string]interface{}{
				"content": []map[string]interface{}{
					{"type": "text", "text": fmt.Sprintf("Error: %v", mcpErr)},
				},
				"isError": true,
			}
		} else {
			resultJSON, marshalErr := json.Marshal(result)
			if marshalErr != nil {
				resp.Error = &MCPError{Code: -32603, Message: "failed to marshal result: " + marshalErr.Error()}
				break
			}
			resp.Result = map[string]interface{}{
				"content": []map[string]interface{}{
					{"type": "text", "text": string(resultJSON)},
				},
			}
		}
	case "resources/list":
		resp.Result = map[string]interface{}{
			"resources": []map[string]interface{}{
				{"uri": "nano://state", "name": "Agent State", "mimeType": "application/json"},
				{"uri": "nano://experiments", "name": "Experiment Journal", "mimeType": "application/json"},
				{"uri": "nano://hypotheses", "name": "Research Agenda", "mimeType": "application/json"},
				{"uri": "nano://metrics", "name": "Hardware Metrics", "mimeType": "application/json"},
				{"uri": "nano://orchestrator_contract", "name": "picoClaw Orchestrator Contract", "mimeType": "text/markdown"},
			},
		}
	case "resources/read":
		var params struct {
			URI string `json:"uri"`
		}
		json.Unmarshal(req.Params, &params)
		resp.Result = e.readMCPResource(params.URI)
	default:
		resp.Error = &MCPError{Code: -32601, Message: "method not found: " + req.Method}
	}
	return resp
}

func mcpShellEnabled() bool {
	return strings.TrimSpace(os.Getenv("NORA_ENABLE_MCP_SHELL")) == "1"
}

func (e *Engine) getMCPTools() []MCPTool {
	tools := []MCPTool{
		{
			Name:        "capture_image",
			Description: "Capture a frame from the CSI camera. Returns image path and metadata.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"output_path": map[string]interface{}{"type": "string", "default": "/tmp/capture.jpg"},
					"mode":        map[string]interface{}{"type": "string", "enum": []string{"none", "npu"}, "default": "none"},
				},
			},
		},
		{
			Name:        "run_yolo",
			Description: "Run YOLO object detection through the canonical Maix Python skill. Supports YOLOv8/YOLOv11-style .cvimodel files via model_path/model_family.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"image_path":    map[string]interface{}{"type": "string"},
					"model_path":    map[string]interface{}{"type": "string", "default": "/root/models/yolov8n_coco_320.cvimodel"},
					"model_family":  map[string]interface{}{"type": "string", "enum": []string{"auto", "yolov8", "yolov11"}, "default": "auto"},
					"backend":       map[string]interface{}{"type": "string", "enum": []string{"maix", "auto", "native"}, "default": "maix"},
					"sampling_step": map[string]interface{}{"type": "integer", "default": 4, "description": "Pixel sampling step for color analysis (1=high precision, 4=high performance)"},
				},
				"required": []string{"image_path"},
			},
		},
		{
			Name:        "scan_i2c",
			Description: "Scan I2C bus for connected devices.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"bus": map[string]interface{}{"type": "string", "default": "1"},
				},
			},
		},
		{
			Name:        "probe_cvitek",
			Description: "Run a deeper Cvitek/Sophgo hardware diagnostic probe.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "probe_sensor",
			Description: "Check CSI camera sensor status via /proc/cvitek/vi.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "capture_audio",
			Description: "Record a short audio clip through the board audio stack.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"duration":    map[string]interface{}{"type": "integer", "default": 2},
					"output_path": map[string]interface{}{"type": "string", "default": "/tmp/capture.wav"},
				},
			},
		},
		{
			Name:        "capture_video",
			Description: "Record a short video clip from the CSI camera.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"duration":    map[string]interface{}{"type": "integer", "default": 3},
					"output_path": map[string]interface{}{"type": "string", "default": "/tmp/capture.mp4"},
				},
			},
		},
		{
			Name:        "adc_read",
			Description: "Read a SARADC channel.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"channel": map[string]interface{}{"type": "string", "default": "0"},
				},
			},
		},
		{
			Name:        "pwm_control",
			Description: "Set PWM period, duty cycle, and enable state.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"channel":    map[string]interface{}{"type": "string", "default": "0"},
					"period":     map[string]interface{}{"type": "string", "default": "1000000"},
					"duty":       map[string]interface{}{"type": "string", "default": "500000"},
					"duty_cycle": map[string]interface{}{"type": "string", "default": "500000"},
					"enable":     map[string]interface{}{"type": "string", "default": "1"},
				},
			},
		},
		{
			Name:        "time_sync",
			Description: "Synchronize or inspect board time through the time_sync skill.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "analyze_image",
			Description: "Convert detections for an image into perception atoms.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"image_path":    map[string]interface{}{"type": "string"},
					"detections":    map[string]interface{}{"type": "array"},
					"sampling_step": map[string]interface{}{"type": "integer", "default": 4},
				},
				"required": []string{"image_path", "detections"},
			},
		},
		{
			Name:        "list_skills",
			Description: "List all available skills (native + external).",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "call_skill",
			Description: "Call any registered skill by name with JSON arguments. Use this instead of direct shell access for hardware capabilities not exposed as first-class MCP tools.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"skill_name": map[string]interface{}{"type": "string"},
					"arguments":  map[string]interface{}{"type": "object"},
					"timeout":    map[string]interface{}{"type": "integer", "default": 30},
				},
				"required": []string{"skill_name"},
			},
		},
		{
			Name:        "get_experiments",
			Description: "Return recent experiment journal entries with keep/discard verdicts.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"count": map[string]interface{}{"type": "integer", "default": 10},
				},
			},
		},
		{
			Name:        "get_hypotheses",
			Description: "Return research agenda hypotheses and their status.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
		{
			Name:        "get_visual_truth",
			Description: "Return current Visual Truth and Command Truth state.",
			InputSchema: map[string]interface{}{"type": "object", "properties": map[string]interface{}{}},
		},
	}
	if mcpShellEnabled() {
		tools = append(tools, MCPTool{
			Name:        "run_shell",
			Description: "Execute a non-hardware shell command on the board (security checked). Prefer dedicated MCP tools or call_skill for camera, TPU, GPIO, I2C, PWM, ADC, and audio.",
			InputSchema: map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"cmd":     map[string]interface{}{"type": "string"},
					"timeout": map[string]interface{}{"type": "integer", "default": 30},
				},
				"required": []string{"cmd"},
			},
		})
	}
	return tools
}

func (e *Engine) mediaRoots() []string {
	raw := []string{"/tmp", os.TempDir(), filepath.Join(e.stateDir, "media")}
	if envDir := strings.TrimSpace(os.Getenv("NORA_MEDIA_DIR")); envDir != "" {
		raw = append(raw, envDir)
	}
	if dir := filepath.Dir(DefaultCapturePath); dir != "" {
		raw = append(raw, dir)
	}
	var roots []string
	seen := map[string]bool{}
	for _, r := range raw {
		if strings.TrimSpace(r) == "" {
			continue
		}
		abs, err := filepath.Abs(r)
		if err != nil {
			continue
		}
		if resolved, err := filepath.EvalSymlinks(abs); err == nil {
			abs = resolved
		}
		abs = filepath.Clean(abs)
		if !seen[abs] {
			seen[abs] = true
			roots = append(roots, abs)
		}
	}
	return roots
}

func (e *Engine) readRoots() []string {
	roots := append([]string{}, e.mediaRoots()...)
	seen := map[string]bool{}
	for _, r := range roots {
		seen[r] = true
	}
	add := func(p string) {
		if strings.TrimSpace(p) == "" {
			return
		}
		abs, err := filepath.Abs(p)
		if err != nil {
			return
		}
		if resolved, err := filepath.EvalSymlinks(abs); err == nil {
			abs = resolved
		}
		abs = filepath.Clean(abs)
		if !seen[abs] {
			seen[abs] = true
			roots = append(roots, abs)
		}
	}
	if cwd, err := os.Getwd(); err == nil {
		add(cwd)
	}
	add(e.stateDir)
	return roots
}

func resolvePathForMedia(path string) (string, error) {
	if path == "" || strings.ContainsRune(path, 0) {
		return "", fmt.Errorf("invalid path")
	}
	for _, part := range strings.FieldsFunc(path, func(r rune) bool { return r == '/' || r == '\\' }) {
		if part == ".." {
			return "", fmt.Errorf("path traversal is not allowed")
		}
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	clean := filepath.Clean(abs)
	cur := clean
	var suffix []string
	for {
		info, err := os.Lstat(cur)
		if err == nil {
			if info.Mode()&os.ModeSymlink != 0 {
				if len(suffix) == 0 {
					return "", fmt.Errorf("symlink target is not allowed: %s", path)
				}
				resolved, err := filepath.EvalSymlinks(cur)
				if err != nil {
					return "", err
				}
				for i := len(suffix) - 1; i >= 0; i-- {
					resolved = filepath.Join(resolved, suffix[i])
				}
				return filepath.Clean(resolved), nil
			}
			if len(suffix) > 0 && !info.IsDir() {
				return "", fmt.Errorf("parent component is not a directory: %s", path)
			}
			resolved, err := filepath.EvalSymlinks(cur)
			if err != nil {
				return "", err
			}
			for i := len(suffix) - 1; i >= 0; i-- {
				resolved = filepath.Join(resolved, suffix[i])
			}
			return filepath.Clean(resolved), nil
		}
		if !os.IsNotExist(err) {
			return "", err
		}
		suffix = append(suffix, filepath.Base(cur))
		parent := filepath.Dir(cur)
		if parent == cur {
			return "", fmt.Errorf("cannot resolve %s", path)
		}
		cur = parent
	}
}

func pathWithinAnyRoots(roots []string, candidate string) bool {
	for _, root := range roots {
		if candidate == root {
			continue
		}
		if isPathWithin(root, candidate) {
			return true
		}
	}
	return false
}

// rejectSymlinkComponentsBelowRoot rejects any symlink component below the
// matching allowed root while permitting an OS-level alias such as macOS
// /tmp -> /private/tmp (the alias is at the root prefix, never below it).
func rejectSymlinkComponentsBelowRoot(rawPath, resolved, root string) error {
	rawClean := filepath.Clean(rawPath)
	rootClean := filepath.Clean(root)
	if rawClean == resolved {
		return nil
	}
	parts := strings.Split(strings.TrimPrefix(rawClean, string(os.PathSeparator)), string(os.PathSeparator))
	prefixLen := -1
	for i := 0; i <= len(parts); i++ {
		prefix := string(os.PathSeparator)
		if i > 0 {
			prefix = string(os.PathSeparator) + strings.Join(parts[:i], string(os.PathSeparator))
		}
		resolvedPrefix, err := filepath.EvalSymlinks(prefix)
		if err == nil && filepath.Clean(resolvedPrefix) == rootClean {
			prefixLen = i
			break
		}
	}
	if prefixLen < 0 {
		return fmt.Errorf("path %q has an unseen symlink parent outside %s", rawPath, rootClean)
	}
	current := string(os.PathSeparator)
	if prefixLen > 0 {
		current = string(os.PathSeparator) + strings.Join(parts[:prefixLen], string(os.PathSeparator))
	}
	for _, part := range parts[prefixLen:] {
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if err == nil && info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("path %q contains a symlink component: %s", rawPath, current)
		}
		if err != nil && !os.IsNotExist(err) {
			return fmt.Errorf("inspect path %q: %v", rawPath, err)
		}
	}
	return nil
}

func matchAllowedRoot(roots []string, resolved string) (string, bool) {
	best := ""
	for _, root := range roots {
		if root == resolved || !isPathWithin(root, resolved) {
			continue
		}
		if len(root) > len(best) {
			best = root
		}
	}
	return best, best != ""
}

func compatibleMediaPath(rawPath, resolved, matchedRoot string) string {
	rawClean := filepath.Clean(rawPath)
	if rawClean == resolved {
		return resolved
	}
	for _, alias := range []struct{ prefix, canonical string }{
		{"/tmp/", "/private/tmp/"}, {"/var/", "/private/var/"},
	} {
		if strings.HasPrefix(rawClean, alias.prefix) && strings.HasPrefix(matchedRoot, strings.TrimSuffix(alias.canonical, "/")) {
			return rawClean
		}
	}
	return resolved
}

func (e *Engine) validateAllowedMediaPath(rawPath, resolved string, roots []string, label string) (string, error) {
	matched, ok := matchAllowedRoot(roots, resolved)
	if !ok {
		return "", fmt.Errorf("%s %q is outside allowed directories", label, rawPath)
	}
	if err := rejectSymlinkComponentsBelowRoot(rawPath, resolved, matched); err != nil {
		return "", err
	}
	return compatibleMediaPath(rawPath, resolved, matched), nil
}

func (e *Engine) checkProtectedTarget(resolved string) error {
	base := filepath.Base(resolved)
	for _, f := range engineFiles {
		if base == f {
			return fmt.Errorf("engine file %q is protected", base)
		}
	}
	if base == ".env" {
		return fmt.Errorf(".env is protected")
	}
	for _, sensitive := range []string{"/etc/shadow", "/etc/gshadow", "/etc/sudoers"} {
		if resolved == sensitive {
			return fmt.Errorf("path %q is protected", resolved)
		}
	}
	return nil
}

func (e *Engine) protectedMediaWriteDirReason(resolved string) string {
	for _, protectedDir := range []string{SkillsDir, TasksDir} {
		if abs, err := filepath.Abs(protectedDir); err == nil {
			if real, err := filepath.EvalSymlinks(abs); err == nil {
				abs = real
			}
			if isPathWithin(abs, resolved) {
				return "inside a protected directory"
			}
		}
	}
	if e.stateDir != "" {
		if abs, err := filepath.Abs(e.stateDir); err == nil {
			if real, err := filepath.EvalSymlinks(abs); err == nil {
				abs = real
			}
			if isPathWithin(abs, resolved) && !isPathWithin(filepath.Join(abs, "media"), resolved) {
				return "inside the protected state directory"
			}
		}
	}
	return ""
}

func (e *Engine) validateMediaWritePath(path string) (string, error) {
	resolved, err := resolvePathForMedia(path)
	if err != nil {
		return "", err
	}
	absPath, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	rawPath := filepath.Clean(absPath)
	safePath, err := e.validateAllowedMediaPath(rawPath, resolved, e.mediaRoots(), "output path")
	if err != nil {
		return "", err
	}
	if err := e.checkProtectedTarget(resolved); err != nil {
		return "", err
	}
	if e.isReadonly(resolved) {
		return "", fmt.Errorf("output path %q is readonly", path)
	}
	if info, err := os.Lstat(resolved); err == nil {
		if info.Mode()&os.ModeSymlink != 0 {
			return "", fmt.Errorf("symlink output path is not allowed: %s", path)
		}
		if info.IsDir() {
			return "", fmt.Errorf("output path %q is a directory", path)
		}
	}
	if reason := e.protectedMediaWriteDirReason(resolved); reason != "" {
		return "", fmt.Errorf("output path %q is %s", path, reason)
	}
	if err := os.MkdirAll(filepath.Dir(resolved), 0755); err != nil {
		return "", fmt.Errorf("create media directory: %w", err)
	}
	if matched, ok := matchAllowedRoot(e.mediaRoots(), resolved); ok {
		if err := rejectSymlinkComponentsBelowRoot(rawPath, resolved, matched); err != nil {
			return "", err
		}
	}
	return safePath, nil
}

func (e *Engine) validateMediaWriteDir(path string) (string, error) {
	resolved, err := resolvePathForMedia(path)
	if err != nil {
		return "", err
	}
	absPath, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	rawPath := filepath.Clean(absPath)
	safePath, err := e.validateAllowedMediaPath(rawPath, resolved, e.mediaRoots(), "output directory")
	if err != nil {
		return "", err
	}
	if err := e.checkProtectedTarget(resolved); err != nil {
		return "", err
	}
	if e.isReadonly(resolved) {
		return "", fmt.Errorf("output directory %q is readonly", path)
	}
	if reason := e.protectedMediaWriteDirReason(resolved); reason != "" {
		return "", fmt.Errorf("output directory %q is %s", path, reason)
	}
	if err := os.MkdirAll(resolved, 0755); err != nil {
		return "", fmt.Errorf("create output directory: %w", err)
	}
	if matched, ok := matchAllowedRoot(e.mediaRoots(), resolved); ok {
		if err := rejectSymlinkComponentsBelowRoot(rawPath, resolved, matched); err != nil {
			return "", err
		}
	}
	return safePath, nil
}

func (e *Engine) validateMediaReadPath(path string) (string, error) {
	resolved, err := resolvePathForMedia(path)
	if err != nil {
		return "", err
	}
	absPath, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	rawPath := filepath.Clean(absPath)
	safePath, err := e.validateAllowedMediaPath(rawPath, resolved, e.readRoots(), "input path")
	if err != nil {
		return "", err
	}
	if err := e.checkProtectedTarget(resolved); err != nil {
		return "", err
	}
	info, statErr := os.Lstat(resolved)
	if statErr != nil {
		if !os.IsNotExist(statErr) {
			return "", fmt.Errorf("stat input path %q: %v", path, statErr)
		}
		// A missing read path must not be usable as an implicit output outside
		// the write-allowed media roots (e.g. a state-dir or cwd path that a
		// capture-capable skill could create). Missing paths inside media roots
		// are already safe write targets (and keep legitimate manifest defaults
		// such as /tmp/capture.jpg usable).
		if !pathWithinAnyRoots(e.mediaRoots(), resolved) {
			return "", fmt.Errorf("input path %q does not exist outside allowed media directories", path)
		}
		if reason := e.protectedMediaWriteDirReason(resolved); reason != "" {
			return "", fmt.Errorf("input path %q is %s", path, reason)
		}
		if e.isReadonly(resolved) {
			return "", fmt.Errorf("input path %q is readonly", path)
		}
		return safePath, nil
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return "", fmt.Errorf("symlink input path is not allowed: %s", path)
	}
	if !info.Mode().IsRegular() {
		return "", fmt.Errorf("input path %q is not a regular file", path)
	}
	return safePath, nil
}

func parsePositiveIntValue(v interface{}) (int, error) {
	switch x := v.(type) {
	case int:
		return x, nil
	case int64:
		return int(x), nil
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) || x != math.Trunc(x) {
			return 0, fmt.Errorf("expected an integer")
		}
		return int(x), nil
	case string:
		n, err := strconv.Atoi(strings.TrimSpace(x))
		if err != nil {
			return 0, fmt.Errorf("expected an integer")
		}
		return n, nil
	default:
		return 0, fmt.Errorf("expected an integer")
	}
}

func (e *Engine) sanitizeSkillMediaParams(name string, params map[string]interface{}) (map[string]interface{}, error) {
	out := make(map[string]interface{}, len(params))
	for k, v := range params {
		out[k] = v
	}
	capture := paramBool(out, "capture", false)
	imagePathIsWrite := false
	switch name {
	case "run_yolo", "run_tdl_detection":
		imagePathIsWrite = capture
	case "vision_state_sync":
		// vision_state_sync always captures a fresh frame to image_path.
		imagePathIsWrite = true
	}
	for k, v := range out {
		lkey := strings.ToLower(k)
		switch lkey {
		case "output_path", "output_dir", "save_path", "output",
			"image_path", "audio_path", "plot_path", "photo_path", "attachment_path",
			"input_path", "source_image_path":
			if v == nil {
				continue
			}
			s, ok := v.(string)
			if !ok {
				return nil, fmt.Errorf("%s: %s must be a string", name, k)
			}
			s = strings.TrimSpace(s)
			if s == "" {
				return nil, fmt.Errorf("%s: %s must not be empty", name, k)
			}
			out[k] = s
			var resolved string
			var err error
			switch lkey {
			case "output_path", "save_path", "output":
				resolved, err = e.validateMediaWritePath(s)
			case "output_dir":
				resolved, err = e.validateMediaWriteDir(s)
			default:
				// Image/media inputs are read-only unless the vision capture
				// path explicitly writes its captured frame to image_path.
				if lkey == "image_path" && imagePathIsWrite {
					resolved, err = e.validateMediaWritePath(s)
				} else {
					resolved, err = e.validateMediaReadPath(s)
				}
			}
			if err != nil {
				return nil, fmt.Errorf("%s: %w", name, err)
			}
			out[k] = resolved
		case "duration":
			if v != nil {
				n, err := parsePositiveIntValue(v)
				minDuration := 1
				if name == "audio_interaction" {
					// duration=0 is the background recording mode for
					// audio_interaction; capture skills still require >=1s.
					minDuration = 0
				}
				if err != nil || n < minDuration || n > 600 {
					return nil, fmt.Errorf("%s: duration must be an integer in %d..600", name, minDuration)
				}
				out[k] = n
			}
		case "fps":
			n, err := parsePositiveIntValue(v)
			if err != nil || n < 1 || n > 60 {
				return nil, fmt.Errorf("%s: fps must be an integer in 1..60", name)
			}
			out[k] = n
		default:
			if lkey == "model_path" {
				continue
			}
			if strings.HasSuffix(lkey, "_path") || strings.HasSuffix(lkey, "_dir") ||
				strings.Contains(lkey, "output") || strings.Contains(lkey, "overwrite") {
				return nil, fmt.Errorf("%s: unsupported path-like parameter %q", name, k)
			}
		}
	}
	return out, nil
}

func (e *Engine) executeMCPTool(name string, args map[string]interface{}) (map[string]interface{}, error) {
	log.Printf("🔌 MCP tool: %s", name)
	if args == nil {
		args = make(map[string]interface{})
	}

	switch name {
	case "capture_image", "capture_audio", "capture_video":
		clean, err := e.sanitizeSkillMediaParams(name, args)
		if err != nil {
			return nil, err
		}
		timeout := 30
		if name == "capture_video" {
			timeout = 60
		}
		return e.callSkill(name, clean, resolveTimeout(timeout))
	case "run_yolo":
		clean, err := e.sanitizeSkillMediaParams("run_yolo", args)
		if err != nil {
			return nil, err
		}
		return e.runYoloWithPerception(clean, resolveTimeout(30))
	case "scan_i2c":
		return e.callSkill("i2c_scan", args, resolveTimeout(10))
	case "probe_cvitek":
		return e.callSkill("probe_cvitek", args, resolveTimeout(10))
	case "probe_sensor":
		return e.callSkill("probe_cvitek", nil, resolveTimeout(10))
	case "adc_read":
		return e.callSkill("adc_read", args, resolveTimeout(10))
	case "pwm_control":
		return e.callSkill("pwm_control", args, resolveTimeout(10))
	case "time_sync":
		return e.callSkill("time_sync", args, resolveTimeout(30))
	case "analyze_image":
		return e.analyzeImageTool(args)
	case "run_shell":
		if !mcpShellEnabled() {
			return nil, fmt.Errorf("run_shell is disabled on the MCP surface; set NORA_ENABLE_MCP_SHELL=1 for explicit operator opt-in")
		}
		cmdStr := paramString(args, "cmd", "")
		if reason := hardwareBoundaryReason(cmdStr); reason != "" {
			return nil, fmt.Errorf("%s", reason)
		}
		if !e.isApproved(cmdStr) {
			return nil, fmt.Errorf("command blocked by security policy")
		}
		return e.runShellCommand(args, paramInt(args, "timeout", 30))
	case "list_skills":
		return nativeListSkills(e, nil)
	case "call_skill":
		skillName := paramString(args, "skill_name", "")
		if skillName == "" {
			return nil, fmt.Errorf("call_skill requires skill_name")
		}
		if err := validateSkillName(skillName); err != nil {
			return nil, err
		}
		skillArgs := make(map[string]interface{})
		if raw, ok := args["arguments"].(map[string]interface{}); ok {
			skillArgs = raw
		} else {
			for k, v := range args {
				if k != "skill_name" && k != "timeout" {
					skillArgs[k] = v
				}
			}
		}
		return e.callSkill(skillName, skillArgs, paramInt(args, "timeout", 30))
	case "get_experiments":
		count := paramInt(args, "count", 10)
		entries := e.loadRecentExperiments(count)
		return map[string]interface{}{"experiments": entries, "total": len(entries)}, nil
	case "get_hypotheses":
		e.mu.Lock()
		hypotheses := make([]Hypothesis, len(e.Program.ResearchAgenda.Hypotheses))
		copy(hypotheses, e.Program.ResearchAgenda.Hypotheses)
		e.mu.Unlock()
		return map[string]interface{}{"hypotheses": hypotheses}, nil
	case "get_visual_truth":
		e.mu.Lock()
		metricsCopy := make(map[string]string, len(e.State.Metrics))
		for k, v := range e.State.Metrics {
			metricsCopy[k] = v
		}
		result := map[string]interface{}{
			"visual_truth":  e.State.VisualTruth,
			"command_truth": e.State.CommandTruth,
			"metrics":       metricsCopy,
		}
		e.mu.Unlock()
		return result, nil
	default:
		return nil, fmt.Errorf("unknown MCP tool: %s", name)
	}
}

func parseSamplingStep(args map[string]interface{}) (int, error) {
	raw, ok := args["sampling_step"]
	if !ok || raw == nil {
		return 4, nil
	}
	switch v := raw.(type) {
	case int:
		if v < 1 || v > 1024 {
			return 0, fmt.Errorf("sampling_step must be an integer between 1 and 1024")
		}
		return v, nil
	case int64:
		if v < 1 || v > 1024 {
			return 0, fmt.Errorf("sampling_step must be an integer between 1 and 1024")
		}
		return int(v), nil
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) || v != math.Trunc(v) || v < 1 || v > 1024 {
			return 0, fmt.Errorf("sampling_step must be a whole integer between 1 and 1024")
		}
		return int(v), nil
	case string:
		n, err := strconv.Atoi(strings.TrimSpace(v))
		if err != nil || n < 1 || n > 1024 {
			return 0, fmt.Errorf("sampling_step must be a whole integer between 1 and 1024")
		}
		return n, nil
	default:
		return 0, fmt.Errorf("sampling_step must be an integer")
	}
}

func (e *Engine) runYoloWithPerception(args map[string]interface{}, timeout int) (map[string]interface{}, error) {
	clean, err := e.sanitizeSkillMediaParams("run_yolo", args)
	if err != nil {
		return nil, err
	}
	result, err := e.callSkill("run_yolo", clean, timeout)
	if result == nil {
		return result, err
	}
	e.attachPerceptionAtoms(result, clean)
	return result, err
}

func (e *Engine) analyzeImageTool(args map[string]interface{}) (map[string]interface{}, error) {
	imagePath := paramString(args, "image_path", "")
	if imagePath == "" {
		return nil, fmt.Errorf("analyze_image requires image_path")
	}
	resolved, err := e.validateMediaReadPath(imagePath)
	if err != nil {
		return nil, err
	}
	detections, ok := args["detections"]
	if !ok {
		return nil, fmt.Errorf("analyze_image requires detections")
	}
	samplingStep, err := parseSamplingStep(args)
	if err != nil {
		return nil, err
	}
	atoms, err := e.perceptionAtomsFromValueChecked(resolved, detections, samplingStep)
	if err != nil {
		return nil, err
	}
	return map[string]interface{}{
		"status":           "success",
		"image_path":       resolved,
		"perception_atoms": atoms,
		"count":            len(atoms),
	}, nil
}

func (e *Engine) attachPerceptionAtoms(result, args map[string]interface{}) {
	imagePath := paramString(result, "image_path", "")
	if imagePath == "" {
		imagePath = paramString(result, "path", "")
	}
	if imagePath == "" {
		imagePath = paramString(args, "image_path", "")
	}
	if imagePath == "" {
		return
	}
	resolvedPath, pathErr := e.validateMediaReadPath(imagePath)
	if pathErr != nil {
		log.Printf("⚠️ perception atoms skipped: invalid image path: %v", pathErr)
		return
	}
	imagePath = resolvedPath

	detectionValue, ok := result["detections"]
	if !ok {
		detectionValue, ok = result["objects"]
	}
	if !ok {
		return
	}

	samplingStep, stepErr := parseSamplingStep(args)
	if stepErr != nil {
		samplingStep = 4
	}
	atoms, err := e.perceptionAtomsFromValueChecked(imagePath, detectionValue, samplingStep)
	if err != nil {
		log.Printf("⚠️ perception atoms skipped: %v", err)
		return
	}
	if len(atoms) == 0 {
		return
	}
	result["perception_atoms"] = atoms
	result["perception_count"] = len(atoms)

	if data, err := json.Marshal(atoms); err == nil {
		e.mu.Lock()
		e.State.VisualTruth = truncateString(string(data), MaxStateLength)
		e.mu.Unlock()
		e.markStateDirty()
	}
}

func (e *Engine) perceptionAtomsFromValueChecked(imagePath string, value interface{}, samplingStep int) ([]PerceptionAtom, error) {
	detections, err := parseRawDetectionsStrict(value)
	if err != nil {
		return nil, err
	}
	if len(detections) == 0 {
		return nil, nil
	}
	return e.readAndAnalyzeImageChecked(imagePath, detections, samplingStep)
}

func (e *Engine) perceptionAtomsFromValue(imagePath string, value interface{}, samplingStep int) []PerceptionAtom {
	atoms, err := e.perceptionAtomsFromValueChecked(imagePath, value, samplingStep)
	if err != nil {
		log.Printf("⚠️ perception atoms failed: %v", err)
		return nil
	}
	return atoms
}

func parseRawDetectionsStrict(value interface{}) ([]RawDetection, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, fmt.Errorf("invalid detections: %w", err)
	}
	var items []map[string]interface{}
	if err := json.Unmarshal(data, &items); err != nil {
		return nil, fmt.Errorf("detections must be an array of objects: %v", err)
	}
	if len(items) > MaxDetectionCount {
		return nil, fmt.Errorf("too many detections (%d > %d)", len(items), MaxDetectionCount)
	}

	detections := make([]RawDetection, 0, len(items))
	for idx, item := range items {
		box := floatSlice(item["box"])
		if len(box) < 4 {
			box = []float64{
				floatValue(item["x"]),
				floatValue(item["y"]),
				floatValue(item["x2"]),
				floatValue(item["y2"]),
			}
		}
		if len(box) < 4 {
			return nil, fmt.Errorf("detection %d is missing a box", idx)
		}
		for _, v := range box[:4] {
			if math.IsNaN(v) || math.IsInf(v, 0) {
				return nil, fmt.Errorf("detection %d has a non-finite box coordinate", idx)
			}
			if math.Abs(v) > 1_000_000 {
				return nil, fmt.Errorf("detection %d box coordinate out of range", idx)
			}
		}

		className := fmt.Sprintf("%v", item["class"])
		if className == "" || className == "<nil>" {
			className = fmt.Sprintf("%v", item["label"])
		}
		if className == "" || className == "<nil>" {
			className = fmt.Sprintf("%v", item["name"])
		}

		confidence := floatValue(item["confidence"])
		if confidence == 0 {
			confidence = floatValue(item["score"])
		}
		if math.IsNaN(confidence) || math.IsInf(confidence, 0) {
			return nil, fmt.Errorf("detection %d has a non-finite confidence", idx)
		}

		detections = append(detections, RawDetection{
			Class:      className,
			Confidence: confidence,
			Box:        box[:4],
		})
	}
	return detections, nil
}

func parseRawDetections(value interface{}) []RawDetection {
	detections, err := parseRawDetectionsStrict(value)
	if err != nil {
		return nil
	}
	return detections
}

func floatSlice(value interface{}) []float64 {
	switch v := value.(type) {
	case []float64:
		return v
	case []interface{}:
		out := make([]float64, 0, len(v))
		for _, item := range v {
			out = append(out, floatValue(item))
		}
		return out
	default:
		return nil
	}
}

func floatValue(value interface{}) float64 {
	switch v := value.(type) {
	case float64:
		return v
	case float32:
		return float64(v)
	case int:
		return float64(v)
	case int64:
		return float64(v)
	case json.Number:
		f, _ := v.Float64()
		return f
	case string:
		f, _ := strconv.ParseFloat(strings.TrimSpace(v), 64)
		return f
	default:
		return 0
	}
}

func (e *Engine) readMCPResource(uri string) interface{} {
	var text string
	switch uri {
	case "nano://state":
		e.mu.Lock()
		data, _ := json.MarshalIndent(e.State, "", "  ")
		e.mu.Unlock()
		text = string(data)
	case "nano://experiments":
		entries := e.loadRecentExperiments(20)
		data, _ := json.MarshalIndent(entries, "", "  ")
		text = string(data)
	case "nano://hypotheses":
		e.mu.Lock()
		hypotheses := make([]Hypothesis, len(e.Program.ResearchAgenda.Hypotheses))
		copy(hypotheses, e.Program.ResearchAgenda.Hypotheses)
		e.mu.Unlock()
		data, _ := json.MarshalIndent(hypotheses, "", "  ")
		text = string(data)
	case "nano://metrics":
		e.mu.Lock()
		metricsCopy := make(map[string]string, len(e.State.Metrics))
		for k, v := range e.State.Metrics {
			metricsCopy[k] = v
		}
		data, _ := json.MarshalIndent(metricsCopy, "", "  ")
		e.mu.Unlock()
		text = string(data)
	case "nano://orchestrator_contract":
		text = strings.Join([]string{
			"# picoClaw Orchestrator Contract",
			"",
			"picoClaw is the planner. nano-os-agent is the deterministic hardware executor.",
			"Before hardware action or error recovery: call list_skills, choose an MCP tool or skill, then execute through capture_image, run_yolo, call_skill, or a task YAML.",
			"Do not run sensor_test, v4l2-ctl, /dev/video*, cvi_tdl_yolo, sample_yolov8, direct .cvimodel runners, i2cset, /sys/class/gpio, /sys/class/pwm, or while-true monitor loops from picoClaw shell.",
			"For camera/vb_pool/video/ION/CMA errors, run the known skill path first: capture_image, camera_init, vision_state_sync, or observe_scene.",
			"For vineyard/weather/treatment questions, do not answer from memory: call list_skills, then the relevant vineyard or farmer-feedback skill, and answer only from current structured JSON plus local YAML/config.",
			"Normal chat discussion must use notify=false; use notify=true only for explicit scheduled/unsolicited Telegram notifications.",
			"For farmer treatment messages, call farmer-feedback-capture with confirmed=false first; do not write local feedback or push Supabase until the farmer confirms product/catalog/area details.",
			"For long monitors, write tasks/*.yaml with repeat and journal_path.",
			"Skills are the source of truth; generic Linux commands are not.",
		}, "\n")
	default:
		text = "unknown resource"
	}
	return map[string]interface{}{
		"contents": []map[string]interface{}{
			{"uri": uri, "mimeType": "application/json", "text": text},
		},
	}
}

func nativeSkillRequiresHardware(name string) bool {
	switch name {
	case "list_skills", "ls_models", "dummy_led_verify":
		return false
	default:
		return true
	}
}

func hardwareSkippedSkillResult(skill string) map[string]interface{} {
	return map[string]interface{}{
		"status": "skipped",
		"reason": "requires board hardware (camera, NPU, I2C, GPIO, or audio capture); none present on this host",
		"skill":  skill,
		"hint":   "run this skill on the board, or set NORA_HARDWARE=1 if devices are passed through",
	}
}

// hasBoardHardware reports whether this host exposes the peripherals a
// hardware skill needs. The executor is portable — the same binary runs on the
// LicheeRV Nano, a laptop, and a cloud VM — so the question is answered from
// the host rather than assumed from the build target.
//
// Presence of any camera, I2C bus, GPIO chip, or ALSA capture device is taken
// as a board-like host. NORA_HARDWARE=1 or 0 overrides the probe for hosts
// that pass devices through indirectly.
func hasBoardHardware() bool {
	if forced, ok := os.LookupEnv("NORA_HARDWARE"); ok {
		switch strings.ToLower(strings.TrimSpace(forced)) {
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		}
	}
	for _, pattern := range []string{
		"/dev/video*", "/dev/i2c-*", "/dev/gpiochip*", "/dev/snd/pcmC*c",
	} {
		if matches, _ := filepath.Glob(pattern); len(matches) > 0 {
			return true
		}
	}
	return false
}

func (e *Engine) checkVideoDevs() {
	matches, _ := filepath.Glob("/dev/video*")
	if len(matches) == 0 {
		log.Printf("⚠️ No video devices found in /dev/ (Driver issue?)")
	} else {
		for _, m := range matches {
			if info, err := os.Stat(m); err == nil {
				log.Printf("📸 Found video device: %s (Perms: %v)", m, info.Mode())
			}
		}
	}
}

func (e *Engine) checkMemoryResource() {
	if data, err := os.ReadFile("/proc/meminfo"); err == nil {
		lines := strings.Split(string(data), "\n")
		for _, line := range lines {
			if strings.HasPrefix(line, "MemTotal:") || strings.HasPrefix(line, "MemAvailable:") || strings.HasPrefix(line, "CmaTotal:") || strings.HasPrefix(line, "CmaFree:") {
				log.Printf("🧠 Memory: %s", strings.TrimSpace(line))
			}
		}
	}

	// ION Heap status (Cvitek relies on ION for NPU/CSI buffers)
	if matches, _ := filepath.Glob("/sys/kernel/debug/ion/*"); len(matches) > 0 {
		log.Printf("🧠 ION Heaps detected: %v", matches)
	}
}

func (e *Engine) checkSensorConfig() {
	// 1. Check for official sensor config files
	paths := []string{"/mnt/data/sensor_cfg.ini", "/root/sensor_cfg.ini", "./sensor_cfg.ini"}
	for _, p := range paths {
		if _, err := os.Stat(p); err == nil {
			log.Printf("📸 Sensor config found: %s", p)
			if data, err := os.ReadFile(p); err == nil {
				lines := strings.Split(string(data), "\n")
				for _, line := range lines {
					if strings.Contains(line, "name =") {
						log.Printf("   -> Sensor: %s", strings.TrimSpace(strings.TrimPrefix(line, "name =")))
						break
					}
				}
			}
			break
		}
	}

	// 2. Check for SDR Firmware / Parameter binaries (v6.8.13)
	paramDir := "/mnt/cfg/param"
	if entries, err := os.ReadDir(paramDir); err == nil {
		log.Printf("📸 Detected Sensor Firmware in %s:", paramDir)
		for _, ent := range entries {
			if strings.Contains(ent.Name(), "cvi_sdr") || strings.HasSuffix(ent.Name(), ".bin") {
				log.Printf("   - %s", ent.Name())
			}
		}
	} else {
		log.Printf("ℹ️  Note: %s not accessible (standard sensor params missing)", paramDir)
	}
}

func fileExistsAndNotEmpty(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Size() > 0
}

// ════════════════════════════════════════════════════════════════════════
// SKILL SYSTEM
// ════════════════════════════════════════════════════════════════════════

func validateSkillName(name string) error {
	if name == "" || len(name) > 64 {
		return fmt.Errorf("invalid skill name")
	}
	if !regexp.MustCompile(`^[A-Za-z0-9_-]+$`).MatchString(name) {
		return fmt.Errorf("invalid skill name: only letters, digits, underscore and hyphen are allowed")
	}
	return nil
}

func resolveSkillDir(name string) (string, error) {
	if err := validateSkillName(name); err != nil {
		return "", err
	}
	absSkills, err := filepath.Abs(SkillsDir)
	if err != nil {
		return "", fmt.Errorf("invalid skills directory: %v", err)
	}
	if resolved, err := filepath.EvalSymlinks(absSkills); err == nil {
		absSkills = resolved
	}
	candidate := filepath.Join(absSkills, name)
	if !isPathWithin(absSkills, candidate) {
		return "", fmt.Errorf("skill %q escapes skills directory", name)
	}
	resolved, err := filepath.EvalSymlinks(candidate)
	if err != nil {
		return "", fmt.Errorf("skill %q not found: %v", name, err)
	}
	if !isPathWithin(absSkills, resolved) {
		return "", fmt.Errorf("skill %q resolves outside skills directory", name)
	}
	info, err := os.Stat(resolved)
	if err != nil || !info.IsDir() {
		return "", fmt.Errorf("skill %q is not a directory", name)
	}
	return resolved, nil
}

func resolveContainedPath(baseDir, rel string, mustExist bool) (string, error) {
	if rel == "" || strings.ContainsRune(rel, 0) || filepath.IsAbs(rel) {
		return "", fmt.Errorf("invalid relative path %q", rel)
	}
	baseAbs, err := filepath.Abs(baseDir)
	if err != nil {
		return "", err
	}
	if resolved, err := filepath.EvalSymlinks(baseAbs); err == nil {
		baseAbs = resolved
	}
	candidate := filepath.Join(baseAbs, rel)
	if !isPathWithin(baseAbs, candidate) {
		return "", fmt.Errorf("path %q escapes %s", rel, baseAbs)
	}
	parent := filepath.Dir(candidate)
	resolvedParent, err := filepath.EvalSymlinks(parent)
	if err != nil {
		return "", fmt.Errorf("parent directory for %q is invalid: %v", rel, err)
	}
	candidate = filepath.Join(resolvedParent, filepath.Base(candidate))
	if !isPathWithin(baseAbs, candidate) {
		return "", fmt.Errorf("path %q escapes %s", rel, baseAbs)
	}
	if mustExist {
		resolved, err := filepath.EvalSymlinks(candidate)
		if err != nil {
			return "", err
		}
		if !isPathWithin(baseAbs, resolved) {
			return "", fmt.Errorf("path %q resolves outside %s", rel, baseAbs)
		}
		info, err := os.Lstat(resolved)
		if err != nil || !info.Mode().IsRegular() {
			return "", fmt.Errorf("path %q is not a regular file", rel)
		}
		return resolved, nil
	}
	return candidate, nil
}

func (e *Engine) callSkill(name string, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	if err := validateSkillName(name); err != nil {
		return nil, err
	}
	if name == "edit_program" {
		return nil, fmt.Errorf("edit_program is not exposed to remote or task callers")
	}
	// Native board-specific SARADC probing must not be shadowed by a simple
	// external iio-only script when the special cv_saradc node exists.
	if name == "adc_read" && specialADCNodeExists() {
		if nativeSkillRequiresHardware("adc_read") && !hasBoardHardware() {
			log.Printf("⏭️  Native skill %q skipped: requires board hardware, none present on this host", name)
			return hardwareSkippedSkillResult(name), nil
		}
		if handler, ok := nativeSkills["adc_read"]; ok {
			result, err := handler(e, params)
			result = normalizeSkillResult(result, err)
			if result != nil {
				e.mu.Lock()
				e.State.SkillResults[name] = cloneResultMap(result)
				e.mu.Unlock()
				e.markStateDirty()
			}
			return result, err
		}
	}
	// 1. Try External Skill FIRST (v6.8.26 — Skill-Led Architecture)
	// If a skill exists in the filesystem, it overrides native code.
	if _, err := e.loadSkillConfig(name); err == nil {
		return e.executeExternalSkill(name, params, timeout)
	}

	// 2. Fallback to Native Skill
	if handler, ok := nativeSkills[name]; ok {
		if nativeSkillRequiresHardware(name) && !hasBoardHardware() {
			log.Printf("⏭️  Native skill %q skipped: requires board hardware, none present on this host", name)
			return hardwareSkippedSkillResult(name), nil
		}
		result, err := handler(e, params)
		result = normalizeSkillResult(result, err)
		if result != nil {
			e.mu.Lock()
			e.State.SkillResults[name] = cloneResultMap(result)
			e.mu.Unlock()
			e.markStateDirty()
		}
		return result, err
	}
	return nil, fmt.Errorf("skill %q not found", name)
}

func (e *Engine) applySkillDefaults(config *SkillConfig, params map[string]interface{}) map[string]interface{} {
	merged := make(map[string]interface{})
	for k, v := range params {
		merged[k] = v
	}
	for _, p := range config.Parameters {
		if _, ok := merged[p.Name]; !ok && p.Default != nil {
			merged[p.Name] = p.Default
		}
	}
	return merged
}

func (e *Engine) loadSkillConfig(name string) (*SkillConfig, error) {
	if err := validateSkillName(name); err != nil {
		return nil, err
	}
	e.skillMu.Lock()
	defer e.skillMu.Unlock()

	skillDir, err := resolveSkillDir(name)
	if err != nil {
		delete(e.skillCache, name)
		delete(e.skillMtime, name)
		return nil, err
	}
	skillMdPath := filepath.Join(skillDir, "SKILL.md")
	mdInfo, err := os.Lstat(skillMdPath)
	if err != nil {
		delete(e.skillCache, name)
		delete(e.skillMtime, name)
		return nil, fmt.Errorf("skill %q manifest not found: %v", name, err)
	}
	if mdInfo.Mode()&os.ModeSymlink != 0 {
		delete(e.skillCache, name)
		delete(e.skillMtime, name)
		return nil, fmt.Errorf("skill %q manifest must not be a symlink", name)
	}
	if !mdInfo.Mode().IsRegular() {
		delete(e.skillCache, name)
		delete(e.skillMtime, name)
		return nil, fmt.Errorf("skill %q manifest is not a regular file", name)
	}
	resolvedMdPath, err := filepath.EvalSymlinks(skillMdPath)
	if err != nil || !isPathWithin(skillDir, resolvedMdPath) {
		delete(e.skillCache, name)
		delete(e.skillMtime, name)
		return nil, fmt.Errorf("skill %q manifest resolves outside its directory", name)
	}
	// Check cache with mtime validation (v6.8.30 — hot-reload)
	if config, ok := e.skillCache[name]; ok {
		if cachedTime, hasMtime := e.skillMtime[name]; hasMtime {
			if !mdInfo.ModTime().After(cachedTime) {
				if config.Command == "" || config.ExecType == "native" {
					return config, nil
				}
				if _, statErr := os.Stat(config.Command); statErr == nil {
					return config, nil // Cache is still fresh
				}
			}
			log.Printf("🔄 Skill %q changed on disk — reloading...", name)
			delete(e.skillCache, name)
			delete(e.skillMtime, name)
		} else {
			delete(e.skillCache, name)
		}
	}

	data, err := os.ReadFile(skillMdPath)
	if err != nil {
		return nil, fmt.Errorf("skill %q manifest unreadable: %v", name, err)
	}
	// Tolerant Frontmatter parsing (v6.7.1)
	content := string(data)
	start := strings.Index(content, "---")
	if start == -1 {
		return nil, fmt.Errorf("no frontmatter start marker in %s", skillMdPath)
	}
	rest := content[start+3:]
	end := strings.Index(rest, "---")
	if end == -1 {
		return nil, fmt.Errorf("no frontmatter end marker in %s", skillMdPath)
	}

	var config SkillConfig
	if err := yaml.Unmarshal([]byte(rest[:end]), &config); err != nil {
		return nil, fmt.Errorf("failed to parse yaml in %s: %v", skillMdPath, err)
	}
	if config.Name == "" {
		config.Name = name
	}
	switch config.ExecType {
	case "shell", "python", "api", "native":
	case "":
		return nil, fmt.Errorf("skill %q manifest is missing exec_type", name)
	default:
		return nil, fmt.Errorf("skill %q has unknown exec_type %q", name, config.ExecType)
	}
	if config.ExecType != "native" {
		if config.Command == "" {
			return nil, fmt.Errorf("skill %q has no command", name)
		}
		if strings.ContainsRune(config.Command, 0) {
			return nil, fmt.Errorf("skill %q command contains NUL", name)
		}
		var candidate string
		if filepath.IsAbs(config.Command) {
			candidate = config.Command
		} else {
			candidate = filepath.Join(skillDir, config.Command)
		}
		if !isPathWithin(skillDir, candidate) {
			return nil, fmt.Errorf("skill %q command escapes its directory", name)
		}
		resolvedCmd, err := filepath.EvalSymlinks(candidate)
		if err != nil {
			return nil, fmt.Errorf("skill %q command not found: %v", name, err)
		}
		if !isPathWithin(skillDir, resolvedCmd) {
			return nil, fmt.Errorf("skill %q command resolves outside its directory", name)
		}
		cmdInfo, err := os.Lstat(resolvedCmd)
		if err != nil || !cmdInfo.Mode().IsRegular() {
			return nil, fmt.Errorf("skill %q command is not a regular file", name)
		}
		if config.ExecType == "shell" && cmdInfo.Mode().Perm()&0111 == 0 {
			if err := os.Chmod(resolvedCmd, 0755); err != nil {
				return nil, fmt.Errorf("skill %q command is not executable: %v", name, err)
			}
		}
		config.Command = resolvedCmd
	}
	log.Printf("📂 Skill %q found at %s", name, skillMdPath)
	e.skillCache[name] = &config
	e.skillMtime[name] = mdInfo.ModTime()
	return &config, nil
}

var skillParamNamePattern = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)

func validateAndFilterSkillParams(config *SkillConfig, params map[string]interface{}) (map[string]interface{}, error) {
	declared := make(map[string]bool, len(config.Parameters))
	for _, p := range config.Parameters {
		declared[p.Name] = true
	}
	out := make(map[string]interface{}, len(params))
	for k, v := range params {
		if !skillParamNamePattern.MatchString(k) {
			return nil, fmt.Errorf("invalid parameter name %q", k)
		}
		if len(declared) > 0 && !declared[k] {
			continue
		}
		out[k] = v
	}
	return out, nil
}

func sortedParamKeys(params map[string]interface{}) []string {
	keys := make([]string, 0, len(params))
	for k := range params {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func (e *Engine) applySkillEnvironment(cmd *exec.Cmd, envVars []string) {
	cmd.Env = scrubSecretEnv(os.Environ())
	sdkLibs := "/root/libs_patch/tpu_sdk_libs:/root/libs_patch/lib:/root/libs_patch/middleware_v2:/root/libs_patch/middleware_v2_3rd:/root/libs_patch:/root/libs_patch/opencv:/lib:/lib64"
	hasLD := false
	for i, ev := range cmd.Env {
		if strings.HasPrefix(ev, "LD_LIBRARY_PATH=") {
			cmd.Env[i] = "LD_LIBRARY_PATH=" + sdkLibs + ":" + strings.TrimPrefix(ev, "LD_LIBRARY_PATH=")
			hasLD = true
			break
		}
	}
	if !hasLD {
		cmd.Env = append(cmd.Env, "LD_LIBRARY_PATH="+sdkLibs)
	}
	sdkPath := "/root/licheerv-toolchain/riscv64-linux-musl-x86_64/bin"
	hasPath := false
	for i, ev := range cmd.Env {
		if strings.HasPrefix(ev, "PATH=") {
			cmd.Env[i] = "PATH=" + sdkPath + ":" + strings.TrimPrefix(ev, "PATH=")
			hasPath = true
			break
		}
	}
	if !hasPath {
		cmd.Env = append(cmd.Env, "PATH="+sdkPath+":"+os.Getenv("PATH"))
	}
	cmd.Env = append(cmd.Env, envVars...)
}

func skillEnvVars(params map[string]interface{}) []string {
	keys := sortedParamKeys(params)
	envVars := make([]string, 0, len(keys))
	for _, k := range keys {
		envVars = append(envVars, fmt.Sprintf("SKILL_%s=%v", strings.ToUpper(k), params[k]))
	}
	return envVars
}

func skillArgv(params map[string]interface{}) []string {
	keys := sortedParamKeys(params)
	parts := make([]string, 0, len(keys))
	for _, k := range keys {
		parts = append(parts, fmt.Sprintf("--%s=%v", k, params[k]))
	}
	return parts
}

func (e *Engine) executeShellSkill(config *SkillConfig, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	if config.Command == "" {
		return nil, fmt.Errorf("skill %s: no command", config.Name)
	}
	filtered, err := validateAndFilterSkillParams(config, params)
	if err != nil {
		return nil, fmt.Errorf("skill %s: %w", config.Name, err)
	}
	inputFmt := config.InputFormat
	if inputFmt == "" {
		inputFmt = "env"
	}

	var argv []string
	var envVars []string
	var stdinData []byte

	switch inputFmt {
	case "env":
		envVars = skillEnvVars(filtered)
	case "stdin":
		stdinData, err = json.Marshal(filtered)
		if err != nil {
			return nil, fmt.Errorf("skill %s: marshal params: %v", config.Name, err)
		}
	case "args":
		argv = skillArgv(filtered)
	default:
		return nil, fmt.Errorf("skill %s: unknown input_format %q", config.Name, inputFmt)
	}

	cmd := exec.Command(config.Command, argv...)
	e.applySkillEnvironment(cmd, envVars)
	cmd.Dir = filepath.Dir(config.Command)
	if stdinData != nil {
		cmd.Stdin = bytes.NewReader(stdinData)
	}

	timeout = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	out, err := executeCmdWithTimeout(cmd, timeout)
	return e.parseSkillOutput(out, config.OutputFormat), err
}

func (e *Engine) executePythonSkill(config *SkillConfig, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	if config.Command == "" {
		return nil, fmt.Errorf("skill %s: no command", config.Name)
	}
	filtered, err := validateAndFilterSkillParams(config, params)
	if err != nil {
		return nil, fmt.Errorf("skill %s: %w", config.Name, err)
	}
	inputFmt := config.InputFormat
	if inputFmt == "" {
		inputFmt = "stdin"
	}

	pythonBin := "python3"
	if resolved, err := exec.LookPath("python3"); err == nil {
		pythonBin = resolved
	}
	var args []string
	args = append(args, config.Command)
	var envVars []string
	var stdinData []byte
	switch inputFmt {
	case "env":
		envVars = skillEnvVars(filtered)
	case "stdin":
		stdinData, err = json.Marshal(filtered)
		if err != nil {
			return nil, fmt.Errorf("skill %s: marshal params: %v", config.Name, err)
		}
	case "args":
		args = append(args, skillArgv(filtered)...)
	default:
		return nil, fmt.Errorf("skill %s: unknown input_format %q", config.Name, inputFmt)
	}

	cmd := exec.Command(pythonBin, args...)
	e.applySkillEnvironment(cmd, envVars)
	cmd.Dir = filepath.Dir(config.Command)
	if stdinData != nil {
		cmd.Stdin = bytes.NewReader(stdinData)
	}

	timeout = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	out, err := executeCmdWithTimeout(cmd, timeout)
	return e.parseSkillOutput(out, config.OutputFormat), err
}

func (e *Engine) executeAPISkill(config *SkillConfig, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	endpoint := strings.TrimSpace(config.Endpoint)
	if endpoint == "" {
		return nil, fmt.Errorf("skill %s: empty endpoint", config.Name)
	}
	filtered, err := validateAndFilterSkillParams(config, params)
	if err != nil {
		return nil, fmt.Errorf("skill %s: %w", config.Name, err)
	}
	for k, v := range filtered {
		placeholder := "{" + k + "}"
		if endpoint == placeholder {
			endpoint = fmt.Sprintf("%v", v)
		} else {
			endpoint = strings.ReplaceAll(endpoint, placeholder, url.PathEscape(fmt.Sprintf("%v", v)))
		}
	}
	if strings.HasPrefix(endpoint, "-") {
		return nil, fmt.Errorf("skill %s: endpoint must not start with '-'", config.Name)
	}
	if strings.ContainsAny(endpoint, " \t\r\n") {
		return nil, fmt.Errorf("skill %s: endpoint must not contain whitespace", config.Name)
	}
	parsedURL, err := url.Parse(endpoint)
	if err != nil {
		return nil, fmt.Errorf("skill %s: invalid endpoint URL: %v", config.Name, err)
	}
	if parsedURL.Scheme != "http" && parsedURL.Scheme != "https" {
		return nil, fmt.Errorf("skill %s: only http/https endpoints are allowed", config.Name)
	}
	if parsedURL.Host == "" {
		return nil, fmt.Errorf("skill %s: endpoint URL requires a host", config.Name)
	}

	method := strings.ToUpper(strings.TrimSpace(config.Method))
	if method == "" {
		method = "GET"
	}
	switch method {
	case "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD":
	default:
		return nil, fmt.Errorf("skill %s: unsupported HTTP method %q", config.Name, method)
	}

	bodyJSON, err := json.Marshal(params)
	if err != nil {
		return nil, fmt.Errorf("skill %s: marshal request body: %v", config.Name, err)
	}
	tmpFile, err := os.CreateTemp("", "api_*.json")
	if err != nil {
		return nil, fmt.Errorf("skill %s: create temp body: %v", config.Name, err)
	}
	tmpName := tmpFile.Name()
	defer os.Remove(tmpName)
	if _, err := tmpFile.Write(bodyJSON); err != nil {
		tmpFile.Close()
		return nil, fmt.Errorf("skill %s: write temp body: %v", config.Name, err)
	}
	if err := tmpFile.Close(); err != nil {
		return nil, fmt.Errorf("skill %s: close temp body: %v", config.Name, err)
	}

	timeout = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	cmd := exec.Command("curl", "-sS", "--proto", "=http,https", "-X", method, "--url", endpoint,
		"-H", "Content-Type: application/json", "--data-binary", "@"+tmpName,
		"--max-time", strconv.Itoa(timeout))
	cmd.Env = scrubSecretEnv(os.Environ())
	out, err := executeCmdWithTimeout(cmd, timeout)
	if err != nil {
		return nil, err
	}
	return e.parseSkillOutput(out, config.OutputFormat), nil
}

func (e *Engine) parseSkillOutput(raw, format string) map[string]interface{} {
	raw = strings.TrimSpace(raw)
	switch format {
	case "json":
		// Find first { and last } to handle noisy output (e.g. combined stderr/stdout)
		start := strings.Index(raw, "{")
		end := strings.LastIndex(raw, "}")
		if start != -1 && end != -1 && end > start {
			jsonPart := raw[start : end+1]
			var r map[string]interface{}
			if err := json.Unmarshal([]byte(jsonPart), &r); err == nil {
				return r
			}
		}
		// Fallback to direct unmarshal if possible
		var r map[string]interface{}
		if err := json.Unmarshal([]byte(raw), &r); err == nil {
			return r
		}
		return map[string]interface{}{"output": raw, "parse_error": "invalid json", "status": "error"}
	case "keyvalue":
		r := make(map[string]interface{})
		for _, line := range strings.Split(raw, "\n") {
			parts := strings.SplitN(line, "=", 2)
			if len(parts) == 2 {
				r[strings.TrimSpace(parts[0])] = strings.TrimSpace(parts[1])
			}
		}
		if len(r) == 0 {
			r["output"] = raw
		}
		return r
	default:
		return map[string]interface{}{"output": raw}
	}
}

// ════════════════════════════════════════════════════════════════════════
// SKILL EVOLUTION — agent creates new skills from discovered patterns
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) createSkill(name, description, scriptContent string) error {
	if !e.Program.SelfImprovement.EvolveSkills {
		return fmt.Errorf("skill evolution disabled")
	}
	if err := validateSkillName(name); err != nil {
		return err
	}
	absSkills, err := filepath.Abs(SkillsDir)
	if err != nil {
		return fmt.Errorf("invalid skills dir: %v", err)
	}
	if resolved, err := filepath.EvalSymlinks(absSkills); err == nil {
		absSkills = resolved
	}
	skillDir := filepath.Join(absSkills, name)
	if !isPathWithin(absSkills, skillDir) {
		return fmt.Errorf("skill %s escapes skills directory", name)
	}
	if _, err := os.Lstat(skillDir); err == nil {
		return fmt.Errorf("skill %s already exists", name)
	}
	if err := os.MkdirAll(skillDir, 0755); err != nil {
		return err
	}

	// Write SKILL.md from template
	tmpl := e.Program.SelfImprovement.SkillTemplate
	if tmpl == "" {
		tmpl = "---\nname: {name}\nexec_type: shell\ncommand: ./run.sh\ninput_format: env\noutput_format: json\ntimeout: 30\n---\n# {name}\n{description}\n"
	}
	skillMD := strings.ReplaceAll(tmpl, "{name}", name)
	skillMD = strings.ReplaceAll(skillMD, "{description}", description)
	if err := writeFileAtomic(filepath.Join(skillDir, "SKILL.md"), []byte(skillMD), 0644); err != nil {
		return err
	}

	// Write run.sh
	if err := writeFileAtomic(filepath.Join(skillDir, "run.sh"), []byte(scriptContent), 0755); err != nil {
		return err
	}

	// Clear cache so it gets reloaded
	e.skillMu.Lock()
	delete(e.skillCache, name)
	delete(e.skillMtime, name)
	e.skillMu.Unlock()
	log.Printf("🔧 Created skill: %s → %s", name, skillDir)
	return nil
}

// ════════════════════════════════════════════════════════════════════════
// ACTION DISPATCHER
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) dispatchAction(action string, params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	// Preserve an omitted timeout (0) so manifest/skill timeouts can be
	// resolved at the final execution boundary. Explicit positive task
	// timeouts are still clamped by the program's max_timeout_seconds.
	t := 0
	if timeout > 0 {
		t = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	}
	if params == nil {
		params = make(map[string]interface{})
	}

	switch action {
	case "shell_cmd":
		return e.runShellCommand(params, t)
	case "call_skill":
		skillName := paramString(params, "skill_name", "")
		if skillName == "" {
			return nil, fmt.Errorf("call_skill requires 'skill_name'")
		}
		if err := validateSkillName(skillName); err != nil {
			return nil, err
		}
		skillParams := make(map[string]interface{})
		for k, v := range params {
			if k != "skill_name" {
				skillParams[k] = v
			}
		}
		return e.callSkillWithAutoGenerate(skillName, skillParams, t)
	case "capture_image":
		clean, err := e.sanitizeSkillMediaParams("capture_image", params)
		if err != nil {
			return nil, err
		}
		return e.callSkill("capture_image", clean, t)
	case "run_yolo":
		return e.runYoloWithPerception(params, t)
	case "audio_record":
		clean, err := e.sanitizeSkillMediaParams("capture_audio_maix", params)
		if err != nil {
			return nil, err
		}
		return e.callSkillWithAutoGenerate("capture_audio_maix", clean, t)
	case "audio_stop":
		return e.nativeAudioStop(params, t)
	case "i2c_scan":
		return e.callSkillWithAutoGenerate("i2c_scan", params, t)
	case "probe_cvitek":
		return e.callSkillWithAutoGenerate("probe_cvitek", params, t)
	case "skill_list":
		return e.callSkillWithAutoGenerate("list_skills", nil, t)
	case "run_python_code":
		return e.executePythonCode(params, t)
	default:
		return e.callSkillWithAutoGenerate(action, params, t)
	}
}

func decodeTasksFile(data []byte) ([]Task, error) {
	var taskList []Task
	seqErr := decodeYAMLStrict(data, &taskList)
	if seqErr == nil && len(taskList) > 0 {
		return taskList, nil
	}

	var wrapper struct {
		Task Task `yaml:"task"`
	}
	wrapErr := decodeYAMLStrict(data, &wrapper)
	if wrapErr == nil && wrapper.Task.ID != "" {
		return []Task{wrapper.Task}, nil
	}

	var t Task
	flatErr := decodeYAMLStrict(data, &t)
	if flatErr == nil && t.ID != "" {
		return []Task{t}, nil
	}
	if flatErr == nil {
		flatErr = fmt.Errorf("task file does not contain a task id")
	}
	for _, candidate := range []error{seqErr, wrapErr, flatErr} {
		if candidate != nil && strings.Contains(candidate.Error(), "not found in type") {
			return nil, candidate
		}
	}
	if flatErr != nil {
		return nil, flatErr
	}
	if seqErr != nil {
		return nil, seqErr
	}
	return nil, fmt.Errorf("task file contains no task")
}

func taskActiveKey(path, id string) string {
	return filepath.Clean(path) + "::" + id
}

func taskStatusSelectable(status string) bool {
	switch status {
	case "pending", "running", "partial", "":
		return true
	}
	return false
}

func (e *Engine) findNextTask() (*Task, error) {
	files, err := os.ReadDir(TasksDir)
	if err != nil {
		return nil, err
	}
	var candidates []*Task
	for _, f := range files {
		if !strings.HasSuffix(f.Name(), ".yaml") && !strings.HasSuffix(f.Name(), ".yml") {
			continue
		}
		path := filepath.Join(TasksDir, f.Name())
		data, err := os.ReadFile(path)
		if err != nil {
			log.Printf("   ⚠️ Failed to read task file %s: %v", f.Name(), err)
			continue
		}
		taskList, err := decodeTasksFile(data)
		if err != nil {
			log.Printf("   ⚠️ Task file %s rejected: %v", f.Name(), err)
			continue
		}
		for i := range taskList {
			t := taskList[i]
			t.SourceFile = path
			status := e.effectiveTaskStatus(path, t.ID, strings.TrimSpace(t.Status))
			t.Status = status
			if !taskStatusSelectable(status) {
				continue
			}
			key := taskActiveKey(path, t.ID)
			e.mu.Lock()
			active := e.activeTasks[key]
			e.mu.Unlock()
			if active {
				continue
			}
			candidates = append(candidates, &t)
		}
	}

	if len(candidates) == 0 {
		return nil, fmt.Errorf("no pending tasks found in %s", TasksDir)
	}

	// Sort by priority (descending), then stable file/id order.
	sort.SliceStable(candidates, func(i, j int) bool {
		if candidates[i].Priority != candidates[j].Priority {
			return candidates[i].Priority > candidates[j].Priority
		}
		if candidates[i].SourceFile != candidates[j].SourceFile {
			return candidates[i].SourceFile < candidates[j].SourceFile
		}
		return candidates[i].ID < candidates[j].ID
	})

	return candidates[0], nil
}

func loadOneShotTask(path string, taskIDs ...string) (*Task, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	tasks, err := decodeTasksFile(data)
	if err != nil {
		return nil, err
	}
	if len(tasks) == 0 {
		return nil, fmt.Errorf("task file %s does not contain a task id", path)
	}
	var t Task
	wantedID := ""
	if len(taskIDs) > 0 {
		wantedID = strings.TrimSpace(taskIDs[0])
	}
	if wantedID != "" {
		matches := 0
		for _, cand := range tasks {
			if cand.ID == wantedID {
				t = cand
				matches++
			}
		}
		if matches == 0 {
			return nil, fmt.Errorf("task id %q not found in %s", wantedID, path)
		}
		if matches > 1 {
			return nil, fmt.Errorf("task id %q is ambiguous in %s", wantedID, path)
		}
	} else {
		t = tasks[0]
	}
	t.SourceFile = path
	if strings.TrimSpace(t.Status) == "" || t.Status == "template" {
		t.Status = "pending"
	}
	return &t, nil
}

func (e *Engine) runShellCommand(params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	cmdStr := paramString(params, "cmd", "")
	tokens, err := parseSafeShellCommand(cmdStr, e)
	if err != nil {
		return nil, fmt.Errorf("command blocked by security policy: %v", err)
	}
	timeout = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	out, err := runCommandWithTimeout(timeout, tokens[0], tokens[1:]...)
	e.mu.Lock()
	e.State.CommandTruth = truncateString(out, MaxStateLength)
	e.mu.Unlock()
	e.markStateDirty()
	return map[string]interface{}{"output": out}, err
}

func (e *Engine) nativeAudioStop(_ map[string]interface{}, _ int) (map[string]interface{}, error) {
	log.Printf("🎙️ Stopping all audio recording processes...")
	cmd := exec.Command("pkill", "arecord")
	cmd.Env = scrubSecretEnv(os.Environ())
	out, _ := cmd.CombinedOutput()
	return map[string]interface{}{
		"status": "stopped",
		"output": string(out),
	}, nil
}

func (e *Engine) executePythonCode(params map[string]interface{}, timeout int) (map[string]interface{}, error) {
	if strings.TrimSpace(os.Getenv("NORA_ALLOW_PYTHON_CODE")) != "1" {
		return nil, fmt.Errorf("run_python_code is disabled; set NORA_ALLOW_PYTHON_CODE=1 for trusted operator use only")
	}
	code := paramString(params, "code", "")
	if strings.TrimSpace(code) == "" {
		return nil, fmt.Errorf("run_python_code requires code")
	}
	dir := e.stateDir
	if dir == "" {
		dir = "."
	}
	if err := os.MkdirAll(dir, 0755); err != nil {
		return nil, fmt.Errorf("python scratch dir: %w", err)
	}
	f, err := os.CreateTemp(dir, "auto_*.py")
	if err != nil {
		return nil, fmt.Errorf("python scratch file: %w", err)
	}
	path := f.Name()
	defer os.Remove(path)
	if err := f.Chmod(0600); err != nil {
		f.Close()
		return nil, err
	}
	if _, err := f.WriteString(code); err != nil {
		f.Close()
		return nil, err
	}
	if err := f.Close(); err != nil {
		return nil, err
	}
	pythonBin := "python3"
	if resolved, err := exec.LookPath("python3"); err == nil {
		pythonBin = resolved
	}
	timeout = clampTimeout(timeout, e.Program.Constraints.MaxTimeout)
	out, err := runCommandWithTimeout(timeout, pythonBin, path)
	e.mu.Lock()
	e.State.CommandTruth = truncateString(out, MaxStateLength)
	e.mu.Unlock()
	e.markStateDirty()
	return map[string]interface{}{"output": out}, err
}

func (e *Engine) executeStepWithRetries(step Step, ctx *taskRuntimeContext) (bool, error, map[string]interface{}) {
	var success bool
	var lastErr error
	var lastResult map[string]interface{}

	maxRetries := step.MaxRetries
	if maxRetries <= 0 {
		maxRetries = e.Program.Strategy.MaxRetries
	}

	for attempt := 0; attempt <= maxRetries; attempt++ {
		params := e.renderParams(ctx, step.Parameters)
		resultData, err := e.dispatchAction(step.Action, params, step.Timeout)
		lastResult = resultData
		status, _ := resultData["status"].(string)
		// A hardware-skipped step is terminal: do not retry it or fail its
		// declared expectations (e.g. expect.status: success) just because no
		// hardware exists on this host.
		if err == nil && status == "skipped" {
			success = true
			lastErr = nil
			break
		}
		if err == nil && (status == "error" || status == "failed") {
			err = fmt.Errorf("skill reported status %s", status)
			if msg, ok := resultData["message"].(string); ok && msg != "" {
				err = fmt.Errorf("skill reported status %s: %s", status, msg)
			}
		}
		if err == nil && e.verifyExpectations(resultData, step.Expect) {
			success = true
			break
		}
		lastErr = err
		if attempt < maxRetries {
			backoff := time.Duration(attempt+1) * 2 * time.Second
			time.Sleep(backoff)
		}
	}

	if lastResult != nil {
		e.storeStepResult(ctx, step, lastResult)
	}
	return success, lastErr, lastResult
}

func (e *Engine) storeStepResult(ctx *taskRuntimeContext, step Step, result map[string]interface{}) {
	if ctx == nil {
		return
	}
	if ctx.vars == nil {
		ctx.vars = make(map[string]map[string]interface{})
	}
	ctx.vars[step.ID] = result
	if step.SaveAs != "" {
		ctx.vars[step.SaveAs] = result
	}
}

func (e *Engine) renderParams(ctx *taskRuntimeContext, params map[string]interface{}) map[string]interface{} {
	rendered := make(map[string]interface{})
	for k, v := range params {
		rendered[k] = e.renderValue(ctx, v)
	}
	return rendered
}

func (e *Engine) renderValue(ctx *taskRuntimeContext, v interface{}) interface{} {
	switch x := v.(type) {
	case string:
		return e.renderString(ctx, x)
	case []interface{}:
		out := make([]interface{}, 0, len(x))
		for _, item := range x {
			out = append(out, e.renderValue(ctx, item))
		}
		return out
	case map[string]interface{}:
		out := make(map[string]interface{})
		for k, item := range x {
			out[k] = e.renderValue(ctx, item)
		}
		return out
	default:
		return v
	}
}

var templateVarPattern = regexp.MustCompile(`\$\{([^}]+)\}`)

func (e *Engine) renderString(ctx *taskRuntimeContext, s string) string {
	now := time.Now()
	return templateVarPattern.ReplaceAllStringFunc(s, func(match string) string {
		key := strings.TrimSuffix(strings.TrimPrefix(match, "${"), "}")
		switch key {
		case "timestamp":
			return now.Format("20060102_150405")
		case "date":
			return now.Format("2006-01-02")
		case "unix":
			return fmt.Sprintf("%d", now.Unix())
		case "iteration":
			e.mu.Lock()
			iter := e.State.Iteration
			e.mu.Unlock()
			return fmt.Sprintf("%d", iter)
		}
		if v, ok := e.lookupRuntimeVar(ctx, key); ok {
			return fmt.Sprintf("%v", v)
		}
		return match
	})
}

func (e *Engine) lookupRuntimeVar(ctx *taskRuntimeContext, expr string) (interface{}, bool) {
	parts := strings.Split(expr, ".")
	if len(parts) == 0 || ctx == nil {
		return nil, false
	}
	current, ok := ctx.vars[parts[0]]
	if !ok {
		return nil, false
	}
	var value interface{} = current
	for _, p := range parts[1:] {
		m, ok := value.(map[string]interface{})
		if !ok {
			return nil, false
		}
		value, ok = m[p]
		if !ok {
			return nil, false
		}
	}
	return value, true
}

func journalDirsFromEnv() []string {
	raw := strings.TrimSpace(os.Getenv("NORA_JOURNAL_DIRS"))
	if raw == "" {
		return nil
	}
	normalized := strings.ReplaceAll(raw, ",", string(os.PathListSeparator))
	if !strings.Contains(raw, ",") && !strings.Contains(raw, ":") {
		normalized = raw
	}
	var dirs []string
	for _, part := range filepath.SplitList(normalized) {
		part = strings.TrimSpace(part)
		if part != "" {
			dirs = append(dirs, part)
		}
	}
	return dirs
}

func safeJournalComponent(s string) string {
	return regexp.MustCompile(`[^A-Za-z0-9_-]+`).ReplaceAllString(s, "_")
}

func normalizeJournalRoot(dir string) (string, string, bool) {
	dir = strings.TrimSpace(dir)
	if dir == "" || strings.ContainsRune(dir, 0) {
		return "", "", false
	}
	abs, err := filepath.Abs(dir)
	if err != nil {
		return "", "", false
	}
	raw := filepath.Clean(abs)
	resolved, err := resolvePathForMedia(raw)
	if err != nil {
		return "", "", false
	}
	return raw, resolved, true
}

func (e *Engine) resolveMonitorJournalPath(taskID string, step Step) string {
	if step.Repeat == nil {
		return ""
	}
	path := strings.TrimSpace(step.Repeat.JournalPath)
	dirs := journalDirsFromEnv()
	if len(dirs) == 0 {
		log.Printf("⚠️ monitor journal disabled: NORA_JOURNAL_DIRS is not set")
		return ""
	}
	var roots []string
	var resolvedRoots []string
	for _, d := range dirs {
		if raw, resolved, ok := normalizeJournalRoot(d); ok {
			roots = append(roots, raw)
			resolvedRoots = append(resolvedRoots, resolved)
		}
	}
	if len(roots) == 0 {
		log.Printf("⚠️ monitor journal disabled: no valid NORA_JOURNAL_DIRS entries")
		return ""
	}
	if path != "" && (strings.ContainsRune(path, 0) || hasParentTraversal(path)) {
		log.Printf("⚠️ monitor journal path rejected (traversal): %q", path)
		return ""
	}
	var candidate string
	switch {
	case path == "":
		name := safeJournalComponent(taskID) + "_" + safeJournalComponent(step.ID) + ".jsonl"
		candidate = filepath.Join(roots[0], name)
	case filepath.IsAbs(path):
		candidate = filepath.Clean(path)
	default:
		candidate = filepath.Join(roots[0], path)
	}
	resolvedCandidate, err := resolvePathForMedia(candidate)
	if err != nil {
		log.Printf("⚠️ monitor journal path rejected (%v): %q", err, candidate)
		return ""
	}
	for _, root := range resolvedRoots {
		if isPathWithin(root, resolvedCandidate) {
			return candidate
		}
	}
	log.Printf("⚠️ monitor journal path outside configured roots: %q", candidate)
	return ""
}

func (e *Engine) appendMonitorObservation(path string, taskID string, step Step, iteration int, success bool, result map[string]interface{}, err error) {
	if path == "" {
		return
	}
	entry := map[string]interface{}{
		"timestamp": time.Now().Format(time.RFC3339),
		"task_id":   taskID,
		"step_id":   step.ID,
		"iteration": iteration,
		"success":   success,
		"result":    result,
	}
	if err != nil {
		entry["error"] = err.Error()
	}
	data, jsonErr := json.Marshal(entry)
	if jsonErr != nil {
		log.Printf("⚠️ monitor journal marshal: %v", jsonErr)
		return
	}
	data = append(data, '\n')
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		log.Printf("⚠️ monitor journal dir %s: %v", filepath.Dir(path), err)
		return
	}
	e.journalMu.Lock()
	defer e.journalMu.Unlock()
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if err != nil {
		log.Printf("⚠️ monitor journal write %s: %v", path, err)
		return
	}
	defer f.Close()
	if _, err := f.Write(data); err != nil {
		log.Printf("⚠️ monitor journal append %s: %v", path, err)
	}
}

func repeatLimit(r *RepeatConfig) int {
	if r == nil {
		return 1
	}
	if r.MaxIterations <= 0 {
		// max_iterations: 0 (with or without duration_sec) means run until
		// the process shuts down or duration_sec elapses.
		return math.MaxInt32
	}
	return r.MaxIterations
}

func repeatJournalPath(step Step) string {
	if step.Repeat == nil {
		return ""
	}
	return step.Repeat.JournalPath
}

// ════════════════════════════════════════════════════════════════════════
// EXPECTATION VERIFICATION
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) verifyExpectations(data map[string]interface{}, expect map[string]interface{}) bool {
	if len(expect) == 0 {
		return data != nil
	}
	if data == nil {
		return false
	}
	for k, target := range expect {
		if strings.HasSuffix(k, "_contains") {
			actualKey := strings.TrimSuffix(k, "_contains")
			actual, ok := data[actualKey]
			if !ok || !strings.Contains(strings.ToLower(fmt.Sprintf("%v", actual)), strings.ToLower(fmt.Sprintf("%v", target))) {
				return false
			}
			continue
		}
		if strings.HasSuffix(k, "_matches") {
			actualKey := strings.TrimSuffix(k, "_matches")
			actual, ok := data[actualKey]
			if !ok {
				return false
			}
			matched, err := regexp.MatchString(fmt.Sprintf("%v", target), fmt.Sprintf("%v", actual))
			if err != nil || !matched {
				return false
			}
			continue
		}
		val, ok := data[k]
		if !ok {
			return false
		}
		if !matchTarget(fmt.Sprintf("%v", val), target) {
			return false
		}
	}
	return true
}

func matchTarget(actual string, target interface{}) bool {
	tStr := fmt.Sprintf("%v", target)
	aLower := strings.ToLower(actual)
	tLower := strings.ToLower(tStr)

	if strings.HasPrefix(tLower, ">=") {
		return compareNumeric(aLower, strings.TrimPrefix(tLower, ">="), func(a, b float64) bool { return a >= b })
	}
	if strings.HasPrefix(tLower, ">") {
		return compareNumeric(aLower, strings.TrimPrefix(tLower, ">"), func(a, b float64) bool { return a > b })
	}
	if strings.HasPrefix(tLower, "<=") {
		return compareNumeric(aLower, strings.TrimPrefix(tLower, "<="), func(a, b float64) bool { return a <= b })
	}
	if strings.HasPrefix(tLower, "<") {
		return compareNumeric(aLower, strings.TrimPrefix(tLower, "<"), func(a, b float64) bool { return a < b })
	}
	if aLower == "true" || aLower == "false" {
		return aLower == tLower
	}
	return actual == tStr
}

func compareNumeric(actualStr, targetStr string, cmp func(float64, float64) bool) bool {
	a, errA := strconv.ParseFloat(strings.TrimSpace(actualStr), 64)
	b, errB := strconv.ParseFloat(strings.TrimSpace(targetStr), 64)
	if errA != nil || errB != nil {
		return actualStr == targetStr
	}
	return cmp(a, b)
}

// ════════════════════════════════════════════════════════════════════════
// TASK MANAGEMENT
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) executeTask(t *Task) {
	defer func() {
		if r := recover(); r != nil {
			log.Printf("🔥 CRITICAL ERROR in task [%s]: %v", t.ID, r)
			log.Printf("🛡️  Recovery triggered. Skipping task and continuing loop...")
			if !e.subAgent {
				e.appendResult(t.ID, "engine", "error", fmt.Sprintf("Panic recovered: %v", r))
			}
			e.mu.Lock()
			e.State.CurrentTaskID = ""
			e.mu.Unlock()
		}
	}()

	log.Printf("🚀 Task [%s] %s (priority %d)", t.ID, t.Name, t.Priority)
	startTime := time.Now()

	// Snapshot metrics BEFORE
	metricsBefore := e.snapshotMetrics()

	e.mu.Lock()
	e.State.CurrentTaskID = t.ID
	e.mu.Unlock()
	t.Status = "running"
	e.saveTaskStatus(t)
	ctx := newTaskRuntimeContext(t.ID)

	stepsRun := 0
	stepsPassed := 0
	stepsSkipped := 0
	failedSteps := 0
	blocked := false

	for _, step := range t.Steps {
		e.markStateDirty()

		var lastErr error
		var lastResult map[string]interface{}
		stepHadSuccess := false
		stepHadSkipped := false
		stepHadFailure := false
		stepHadFatalFailure := false
		stepStarted := time.Now()
		iterations := repeatLimit(step.Repeat)
		journalPath := e.resolveMonitorJournalPath(t.ID, step)

		for iteration := 1; iteration <= iterations; iteration++ {
			if atomic.LoadInt32(&e.shutdownFlag) == 1 {
				break
			}
			if step.Repeat != nil && step.Repeat.DurationSec > 0 && time.Since(stepStarted) >= time.Duration(step.Repeat.DurationSec)*time.Second {
				break
			}

			stepsRun++
			success, err, result := e.executeStepWithRetries(step, ctx)
			lastErr = err
			lastResult = result
			stepSkippedTerminal := false
			if success {
				if status, _ := result["status"].(string); status == "skipped" {
					stepHadSkipped = true
					stepSkippedTerminal = true
					stepsSkipped++
					if !e.subAgent {
						e.appendResult(t.ID, step.ID, "skip", step.Action)
					}
					reason, _ := result["reason"].(string)
					log.Printf("  ⏭️  Step %s skipped (%d/%d): %s", step.ID, iteration, iterations, reason)
				} else {
					stepHadSuccess = true
					stepsPassed++
					if !e.subAgent {
						e.appendResult(t.ID, step.ID, "keep", step.Action)
					}
					log.Printf("  ✅ Step %s succeeded (%d/%d)", step.ID, iteration, iterations)
				}
			} else {
				stepHadFailure = true
				e.appendMonitorObservation(journalPath, t.ID, step, iteration, success, result, err)
				if step.Repeat == nil || !step.Repeat.ContinueOnFail {
					stepHadFatalFailure = true
					break
				}
				if step.Repeat != nil && iteration < iterations && step.Repeat.IntervalSec > 0 &&
					atomic.LoadInt32(&e.shutdownFlag) == 0 {
					time.Sleep(time.Duration(step.Repeat.IntervalSec) * time.Second)
				}
				continue
			}

			e.appendMonitorObservation(journalPath, t.ID, step, iteration, success, result, err)
			if stepSkippedTerminal {
				// A hardware-skipped step is terminal: repeating cannot make it
				// succeed and an unbounded repeat would spin MaxInt32 times.
				break
			}
			if step.Repeat != nil && iteration < iterations && step.Repeat.IntervalSec > 0 &&
				atomic.LoadInt32(&e.shutdownFlag) == 0 {
				time.Sleep(time.Duration(step.Repeat.IntervalSec) * time.Second)
			}
		}

		stepFailed := stepHadFatalFailure || (stepHadFailure && !stepHadSuccess && !stepHadSkipped)
		if stepFailed {
			failedSteps++
			errMsg := "Expectation verification failed"
			if lastErr != nil {
				errMsg = lastErr.Error()
			} else if lastResult != nil {
				if msg, ok := lastResult["message"].(string); ok {
					errMsg = msg
				} else if status, ok := lastResult["status"].(string); ok && status == "error" {
					errMsg = "Skill reported error status"
				}
			}
			failureEntry := fmt.Sprintf("%s/%s: %s (%s)", t.ID, step.ID, step.Action, errMsg)
			e.mu.Lock()
			e.State.RecentFailures = append(e.State.RecentFailures, failureEntry)
			if len(e.State.RecentFailures) > 10 {
				e.State.RecentFailures = e.State.RecentFailures[len(e.State.RecentFailures)-10:]
			}
			e.mu.Unlock()

			if step.OnFail == "block" {
				t.Status = "blocked"
				blocked = true
				if !e.subAgent {
					e.appendResult(t.ID, step.ID, "crash", "blocked: "+errMsg)
				}
				log.Printf("  🛑 Step %s blocked task: %s", step.ID, errMsg)

				// Try spawning sub-agent for blocked task
				if !e.subAgent && e.shouldSpawnSubAgent("blocked_task") && t.SourceFile != "" {
					if spawnErr := e.spawnSubAgent(t.SourceFile, t.ID); spawnErr != nil {
						log.Printf("⚠️ Failed to spawn sub-agent for %s: %v", t.ID, spawnErr)
						e.appendResult(t.ID, step.ID, "error", "sub-agent spawn failed: "+spawnErr.Error())
					}
				}
				break
			}
			if !e.subAgent {
				e.appendResult(t.ID, step.ID, "discard", errMsg)
			}
			log.Printf("  ❌ Step %s failed: %s", step.ID, errMsg)
		}
	}

	// Refresh metrics AFTER
	e.updateMetrics()
	metricsAfter := e.snapshotMetrics()
	duration := time.Since(startTime)

	// Score the experiment
	verdict := e.scoreExperiment(metricsBefore, metricsAfter)

	// Determine completion status
	if !blocked {
		if failedSteps > 0 {
			if stepsPassed > 0 {
				t.Status = "partial"
			} else {
				t.Status = "failed"
			}
		} else if stepsPassed > 0 {
			if e.checkSuccessCriteria(t) {
				t.Status = "completed"
			} else {
				t.Status = "pending" // Missing success criteria (e.g. file not found)
				log.Printf("  ⚠️ Task steps passed but success criteria not met yet")
			}
		} else if stepsSkipped > 0 {
			t.Status = "skipped"
		} else {
			t.Status = "failed"
		}
	}
	e.saveTaskStatus(t)

	e.mu.Lock()
	iterForLog := e.State.Iteration
	e.mu.Unlock()
	log.Printf("📊 Experiment #%d: %v [%s]", iterForLog, t.Name, verdict)
	e.logExperiment(*t, verdict)

	// Record experiment
	summary := fmt.Sprintf("%d/%d steps passed, verdict=%s", stepsPassed, stepsRun, verdict)
	if stepsSkipped > 0 {
		summary = fmt.Sprintf("%d/%d steps passed, %d skipped, verdict=%s", stepsPassed, stepsRun, stepsSkipped, verdict)
	}
	e.mu.Lock()
	e.State.ExperimentNum++
	num := e.State.ExperimentNum
	e.mu.Unlock()

	if !e.subAgent {
		entry := ExperimentEntry{
			ID:            num,
			Timestamp:     time.Now().Format(time.RFC3339),
			TaskID:        t.ID,
			TaskName:      t.Name,
			HypothesisRef: t.HypothesisRef,
			MetricsBefore: metricsBefore,
			MetricsAfter:  metricsAfter,
			StepsRun:      stepsRun,
			StepsPassed:   stepsPassed,
			StepsSkipped:  stepsSkipped,
			Duration:      duration.String(),
			Verdict:       verdict,
			Summary:       summary,
		}
		e.appendExperiment(entry)
	}

	// History
	e.mu.Lock()
	histEntry := fmt.Sprintf("[%d] %s → %s (%s)", e.State.Iteration, t.Name, t.Status, verdict)
	e.State.History = append(e.State.History, histEntry)
	if len(e.State.History) > e.Program.Loop.ContextWindow {
		e.State.History = e.State.History[len(e.State.History)-e.Program.Loop.ContextWindow:]
	}
	if e.State.CurrentTaskID == t.ID {
		e.State.CurrentTaskID = ""
	}
	e.mu.Unlock()
	e.markStateDirty()

	// Spawn subtasks
	if !e.subAgent {
		e.spawnSubtasks(t)
	}
}

func (e *Engine) logExperiment(t Task, verdict string) {
	if t.HypothesisRef == "" {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()

	// Ensure hypothesis status is updated in the persistent agenda
	for i := range e.Program.ResearchAgenda.Hypotheses {
		h := &e.Program.ResearchAgenda.Hypotheses[i]
		if h.ID == t.HypothesisRef {
			// Refine "keep/discard" into "confirmed/refuted"
			switch verdict {
			case "keep":
				h.Status = "confirmed"
			case "discard":
				h.Status = "refuted"
			default:
				h.Status = verdict
			}
			log.Printf("🔬 Hypothesis %s final status: %s", h.ID, h.Status)
			break
		}
	}
}

func resolveContainedSubtaskSource(rootAbs, rel string) (string, error) {
	rel = strings.TrimSpace(rel)
	if rel == "" || strings.ContainsRune(rel, 0) {
		return "", fmt.Errorf("invalid subtask file path %q", rel)
	}
	if filepath.IsAbs(rel) || hasParentTraversal(rel) {
		return "", fmt.Errorf("subtask file path %q must be a relative path without traversal", rel)
	}
	candidate := filepath.Join(rootAbs, rel)
	if !isPathWithin(rootAbs, candidate) {
		return "", fmt.Errorf("subtask file path %q escapes task root", rel)
	}
	relPath, err := filepath.Rel(rootAbs, candidate)
	if err != nil {
		return "", err
	}
	cur := rootAbs
	for _, part := range strings.Split(relPath, string(filepath.Separator)) {
		if part == "" || part == "." {
			continue
		}
		cur = filepath.Join(cur, part)
		info, err := os.Lstat(cur)
		if err != nil {
			return "", fmt.Errorf("subtask file %q: %v", rel, err)
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return "", fmt.Errorf("subtask file path %q must not contain symlinks", rel)
		}
		if cur == candidate && !info.Mode().IsRegular() {
			return "", fmt.Errorf("subtask file %q is not a regular file", rel)
		}
	}
	return candidate, nil
}

func (e *Engine) spawnSubtasks(parent *Task) {
	if parent == nil {
		return
	}
	sourceRoot := TasksDir
	if strings.TrimSpace(parent.SourceFile) != "" {
		sourceRoot = filepath.Dir(parent.SourceFile)
	}
	rootAbs, err := filepath.Abs(sourceRoot)
	if err != nil {
		log.Printf("⚠️ Subtask root invalid: %v", err)
		return
	}
	if resolved, err := filepath.EvalSymlinks(rootAbs); err == nil {
		rootAbs = resolved
	} else {
		log.Printf("⚠️ Subtask source root %s rejected: %v", rootAbs, err)
		return
	}
	if err := os.MkdirAll(TasksDir, 0755); err != nil {
		log.Printf("⚠️ Subtask tasks dir %s: %v", TasksDir, err)
		return
	}
	tasksAbs, err := filepath.Abs(TasksDir)
	if err != nil {
		log.Printf("⚠️ Subtask target dir invalid: %v", err)
		return
	}
	if resolved, err := filepath.EvalSymlinks(tasksAbs); err == nil {
		tasksAbs = resolved
	}
	for _, sub := range parent.Subtasks {
		sourcePath, err := resolveContainedSubtaskSource(rootAbs, sub.File)
		if err != nil {
			log.Printf("⚠️ Subtask %q rejected: %v", sub.Name, err)
			continue
		}
		base := filepath.Base(strings.TrimSpace(sub.File))
		if base == "" || base == "." || base == ".." {
			log.Printf("⚠️ Subtask %q has an invalid target name", sub.Name)
			continue
		}
		targetPath := filepath.Join(tasksAbs, base)
		if !isPathWithin(tasksAbs, targetPath) {
			log.Printf("⚠️ Subtask %q target escapes tasks directory", sub.Name)
			continue
		}
		if info, err := os.Lstat(targetPath); err == nil {
			if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
				log.Printf("⚠️ Subtask target %q is not a regular file; refusing", targetPath)
			}
			continue
		} else if !os.IsNotExist(err) {
			log.Printf("⚠️ Subtask target stat %s: %v", targetPath, err)
			continue
		}
		data, err := os.ReadFile(sourcePath)
		if err != nil {
			log.Printf("⚠️ Subtask %q read failed: %v", sub.Name, err)
			continue
		}
		if err := writeFileAtomic(targetPath, data, 0644); err != nil {
			log.Printf("⚠️ Subtask %q write failed: %v", sub.Name, err)
			continue
		}
		log.Printf("📋 Spawned subtask: %s → %s", sub.Name, targetPath)
	}
}

func (e *Engine) shouldSpawnSubAgent(trigger string) bool {
	for _, t := range e.Program.SubAgents.SpawnOn {
		if t == trigger {
			return true
		}
	}
	return false
}

func (e *Engine) checkSuccessCriteria(t *Task) bool {
	if len(t.SuccessCriteria) == 0 {
		return true // No criteria = success
	}

	for _, crit := range t.SuccessCriteria {
		if strings.HasPrefix(crit, "test -f ") {
			path := strings.TrimPrefix(crit, "test -f ")
			if _, err := os.Stat(path); err != nil {
				return false
			}
		} else if strings.HasPrefix(crit, "test ! -f ") {
			path := strings.TrimPrefix(crit, "test ! -f ")
			if _, err := os.Stat(path); err == nil {
				return false
			}
		} else if strings.HasPrefix(crit, "grep ") {
			// Format: grep <pattern> <file>
			parts := strings.SplitN(strings.TrimPrefix(crit, "grep "), " ", 2)
			if len(parts) == 2 {
				pattern, path := parts[0], parts[1]
				_, err := runCommandWithTimeout(10, "grep", "-q", pattern, path)
				if err != nil {
					return false
				}
			}
		} else if crit == "successful_exit" {
			// This is implicitly handled by stepsPassed == stepsRun,
			// but we can add more logic here if needed.
		}
	}
	return true
}

func mappingScalar(node *yaml.Node, key string) (string, bool) {
	if node == nil || node.Kind != yaml.MappingNode {
		return "", false
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		if node.Content[i].Value == key && node.Content[i+1].Kind == yaml.ScalarNode {
			return node.Content[i+1].Value, true
		}
	}
	return "", false
}

func mappingNode(node *yaml.Node, key string) *yaml.Node {
	if node == nil || node.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		if node.Content[i].Value == key && node.Content[i+1].Kind == yaml.MappingNode {
			return node.Content[i+1]
		}
	}
	return nil
}

func setMappingScalar(node *yaml.Node, key, value string) {
	if node == nil || node.Kind != yaml.MappingNode {
		return
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		if node.Content[i].Value == key {
			node.Content[i+1].Value = value
			node.Content[i+1].Tag = "!!str"
			node.Content[i+1].Kind = yaml.ScalarNode
			return
		}
	}
	node.Content = append(node.Content,
		&yaml.Node{Kind: yaml.ScalarNode, Tag: "!!str", Value: key},
		&yaml.Node{Kind: yaml.ScalarNode, Tag: "!!str", Value: value},
	)
}

func setTaskStatusNode(node *yaml.Node, taskID, status string) bool {
	if node == nil {
		return false
	}
	if node.Kind == yaml.SequenceNode {
		for _, item := range node.Content {
			if id, ok := mappingScalar(item, "id"); ok && id == taskID {
				setMappingScalar(item, "status", status)
				return true
			}
		}
		return false
	}
	if node.Kind == yaml.MappingNode {
		if taskNode := mappingNode(node, "task"); taskNode != nil {
			if id, ok := mappingScalar(taskNode, "id"); ok && id == taskID {
				setMappingScalar(taskNode, "status", status)
				return true
			}
			return false
		}
		if id, ok := mappingScalar(node, "id"); ok && id == taskID {
			setMappingScalar(node, "status", status)
			return true
		}
	}
	return false
}

func updateTaskStatusFile(path, taskID, status string) error {
	if info, err := os.Stat(path); err == nil {
		if info.Mode().Perm()&0222 == 0 {
			return fmt.Errorf("task file %s is read-only", path)
		}
	}
	if dirInfo, err := os.Stat(filepath.Dir(path)); err == nil {
		if dirInfo.Mode().Perm()&0222 == 0 {
			return fmt.Errorf("task directory %s is read-only", filepath.Dir(path))
		}
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	doc := &yaml.Node{}
	if err := yaml.Unmarshal(data, doc); err != nil {
		return fmt.Errorf("parse %s: %w", path, err)
	}
	if doc.Kind != yaml.DocumentNode || len(doc.Content) == 0 {
		return fmt.Errorf("empty task document %s", path)
	}
	if !setTaskStatusNode(doc.Content[0], taskID, status) {
		return fmt.Errorf("task %s not found in %s", taskID, path)
	}
	updated, err := yaml.Marshal(doc)
	if err != nil {
		return err
	}
	return writeFileAtomic(path, updated, 0644)
}

func (e *Engine) saveTaskStatus(t *Task) {
	if t.SourceFile == "" || e.subAgent {
		return
	}
	key := taskStatusKey(t.SourceFile, t.ID)
	e.fileMu.Lock()
	err := updateTaskStatusFile(t.SourceFile, t.ID, t.Status)
	e.fileMu.Unlock()
	if err == nil {
		if _, hadSidecar := e.sidecarTaskStatus(key); hadSidecar {
			e.clearSidecarTaskStatus(key)
			e.saveState()
		} else {
			e.markStateDirty()
		}
		return
	}
	log.Printf("⚠️ task status write failed for %s (%s): %v; persisting sidecar", t.SourceFile, t.ID, err)
	e.setSidecarTaskStatus(key, t.Status)
	e.saveState()
}

func (e *Engine) updateMetrics() {
	changed := false
	for name, metric := range e.Program.Metrics {
		if !isSafeMetricCheck(metric.Check) {
			e.mu.Lock()
			e.State.Metrics[name] = "blocked"
			e.mu.Unlock()
			changed = true
			continue
		}
		cmdStr := metric.Check
		timeout := clampTimeout(e.Program.Constraints.MaxTimeout, e.Program.Constraints.MaxTimeout)
		out, err := runCommandWithTimeout(timeout, "sh", "-c", cmdStr)
		val := strings.TrimSpace(out)
		if err != nil {
			val = "error"
		}
		e.mu.Lock()
		e.State.Metrics[name] = val
		e.mu.Unlock()
		changed = true
	}
	if changed {
		e.markStateDirty()
	}
}

// ════════════════════════════════════════════════════════════════════════
// COMMAND EXECUTION
// ════════════════════════════════════════════════════════════════════════

type cappedBuffer struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	limit     int
	truncated bool
	overflow  chan struct{}
	once      sync.Once
}

func newCappedBuffer(limit int) *cappedBuffer {
	return &cappedBuffer{limit: limit, overflow: make(chan struct{})}
}

func (c *cappedBuffer) Write(p []byte) (int, error) {
	overflowed := false
	c.mu.Lock()
	if c.limit > 0 && c.buf.Len() < c.limit {
		remaining := c.limit - c.buf.Len()
		if len(p) <= remaining {
			c.buf.Write(p)
		} else {
			c.buf.Write(p[:remaining])
			c.truncated = true
			overflowed = true
		}
	} else if c.limit > 0 {
		c.truncated = true
		overflowed = true
	} else {
		c.buf.Write(p)
	}
	c.mu.Unlock()
	if overflowed {
		c.once.Do(func() { close(c.overflow) })
	}
	return len(p), nil
}

func (c *cappedBuffer) String() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	s := c.buf.String()
	if c.truncated {
		s += "\n...[output truncated]"
	}
	return s
}

const commandMemoryPollInterval = 100 * time.Millisecond

// parseVmRSSKB extracts the VmRSS value in kB from /proc/<pid>/status content.
func parseVmRSSKB(status string) (int64, bool) {
	for _, line := range strings.Split(status, "\n") {
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, "VmRSS:") {
			continue
		}
		fields := strings.Fields(strings.TrimPrefix(line, "VmRSS:"))
		if len(fields) == 0 {
			return 0, false
		}
		kb, err := strconv.ParseInt(fields[0], 10, 64)
		if err != nil || kb < 0 {
			return 0, false
		}
		return kb, true
	}
	return 0, false
}

// readProcessRSSKB reads a process's resident set size from procfs.
func readProcessRSSKB(pid int) (int64, bool) {
	if pid <= 0 {
		return 0, false
	}
	data, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "status"))
	if err != nil {
		return 0, false
	}
	return parseVmRSSKB(string(data))
}

// processTreeRSSKB sums resident memory for a process and its descendants.
func processTreeRSSKB(root int) int64 {
	var total int64
	if kb, ok := readProcessRSSKB(root); ok {
		total += kb
	}
	for _, pid := range collectDescendantPIDs(root) {
		if kb, ok := readProcessRSSKB(pid); ok {
			total += kb
		}
	}
	return total
}

func rssExceedsLimit(treeRSSKB, limitKB int64) bool {
	return limitKB > 0 && treeRSSKB > limitKB
}

// watchProcessTreeMemory polls the child tree and kills its process group once
// resident memory exceeds limitKB. It exits when stopped or after killing.
func watchProcessTreeMemory(pid int, limitKB int64, exceeded *atomic.Bool, stop <-chan struct{}, done chan<- struct{}) {
	defer close(done)
	ticker := time.NewTicker(commandMemoryPollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-stop:
			return
		default:
		}
		if rssExceedsLimit(processTreeRSSKB(pid), limitKB) {
			select {
			case <-stop:
				return
			default:
			}
			if exceeded != nil {
				exceeded.Store(true)
			}
			descendants := collectDescendantPIDs(pid)
			signalDescendants(descendants, pid, syscall.SIGKILL)
			return
		}
		select {
		case <-stop:
			return
		case <-ticker.C:
		}
	}
}

func collectDescendantPIDs(root int) []int {
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	children := make(map[int][]int)
	for _, ent := range entries {
		pid, err := strconv.Atoi(ent.Name())
		if err != nil {
			continue
		}
		data, err := os.ReadFile(filepath.Join("/proc", ent.Name(), "stat"))
		if err != nil {
			continue
		}
		text := string(data)
		idx := strings.LastIndex(text, ")")
		if idx < 0 || idx+2 >= len(text) {
			continue
		}
		fields := strings.Fields(text[idx+2:])
		if len(fields) < 2 {
			continue
		}
		ppid, err := strconv.Atoi(fields[1])
		if err != nil {
			continue
		}
		children[ppid] = append(children[ppid], pid)
	}
	var out []int
	queue := []int{root}
	seen := map[int]bool{root: true}
	for len(queue) > 0 {
		current := queue[0]
		queue = queue[1:]
		for _, child := range children[current] {
			if seen[child] {
				continue
			}
			seen[child] = true
			out = append(out, child)
			queue = append(queue, child)
		}
	}
	return out
}

func signalDescendants(descendants []int, pid int, sig syscall.Signal) {
	for _, child := range descendants {
		syscall.Kill(child, sig)
	}
	if pid > 0 {
		syscall.Kill(-pid, sig)
		syscall.Kill(pid, sig)
	}
}

func executeCmdWithTimeout(cmd *exec.Cmd, timeoutSec int) (string, error) {
	if timeoutSec <= 0 {
		timeoutSec = DefaultMaxTimeoutSeconds
	}
	if timeoutSec > MaxCommandTimeoutSeconds {
		timeoutSec = MaxCommandTimeoutSeconds
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if cmd.WaitDelay == 0 {
		cmd.WaitDelay = 2 * time.Second
	}
	buf := newCappedBuffer(MaxCommandOutputBytes)
	cmd.Stdout = buf
	cmd.Stderr = buf
	if err := cmd.Start(); err != nil {
		return "", err
	}

	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()

	limitKB := commandMemoryLimitKB.Load()
	var memoryExceeded atomic.Bool
	if runtime.GOOS == "linux" && limitKB > 0 && cmd.Process != nil {
		stopWatchdog := make(chan struct{})
		watchdogDone := make(chan struct{})
		go watchProcessTreeMemory(cmd.Process.Pid, limitKB, &memoryExceeded, stopWatchdog, watchdogDone)
		defer func() {
			close(stopWatchdog)
			<-watchdogDone
		}()
	}

	select {
	case err := <-done:
		if memoryExceeded.Load() {
			return buf.String(), fmt.Errorf("memory limit exceeded (%d KB)", limitKB)
		}
		return buf.String(), err
	case <-buf.overflow:
		terminateCommandTreeAfterGrace(cmd, done, 250*time.Millisecond, 750*time.Millisecond)
		return buf.String(), fmt.Errorf("output limit exceeded (%d bytes)", MaxCommandOutputBytes)
	case <-time.After(time.Duration(timeoutSec) * time.Second):
		terminateCommandTreeAfterGrace(cmd, done, 500*time.Millisecond, 1*time.Second)
		return buf.String(), fmt.Errorf("timeout %ds", timeoutSec)
	}
}

func terminateCommandTreeAfterGrace(cmd *exec.Cmd, done <-chan error, grace, finalWait time.Duration) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	pid := cmd.Process.Pid
	descendants := collectDescendantPIDs(pid)
	signalDescendants(descendants, pid, syscall.SIGTERM)
	timer := time.NewTimer(grace)
	exited := false
	select {
	case <-done:
		exited = true
		// Let the grace period elapse so descendants can handle SIGTERM, then
		// always escalate even though the direct child has already exited.
		<-timer.C
	case <-timer.C:
	}
	timer.Stop()
	// Always SIGKILL the captured process group/descendants after grace. A
	// leader can exit while background descendants ignore SIGTERM, so skipping
	// the kill when done fires leaks those descendants.
	if current := collectDescendantPIDs(pid); len(current) > 0 {
		descendants = append(descendants, current...)
	}
	signalDescendants(descendants, pid, syscall.SIGKILL)
	if !exited {
		select {
		case <-done:
		case <-time.After(finalWait):
		}
	}
}

func runCommandWithTimeout(timeoutSec int, name string, args ...string) (string, error) {
	cmd := exec.Command(name, args...)
	cmd.Env = scrubSecretEnv(os.Environ())
	return executeCmdWithTimeout(cmd, timeoutSec)
}

// ════════════════════════════════════════════════════════════════════════
// CORE LOOP + MAIN
// ════════════════════════════════════════════════════════════════════════

func (e *Engine) waitForActiveTasks() {
	done := make(chan struct{})
	go func() {
		e.activeWG.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(30 * time.Second):
	}
}

func (e *Engine) Run() {
	// Check if running as sub-agent
	if isSubAgent() {
		e.runSubAgentMode()
		return
	}

	e.StartMCPServer()
	e.StartFederatedServer()

	shutdown := make(chan os.Signal, 1)
	signal.Notify(shutdown, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-shutdown
		log.Println("🛑 Shutdown — flushing state + archiving experiments...")
		atomic.StoreInt32(&e.shutdownFlag, 1)
		e.archiveExperiments()
		e.saveState()
		os.Exit(0)
	}()

	// Init results.tsv under the state directory.
	resultsPath := filepath.Join(e.stateDir, "results.tsv")
	if _, err := os.Stat(resultsPath); os.IsNotExist(err) {
		if werr := os.WriteFile(resultsPath, []byte("time\ttask\tstep\tstatus\tdescription\n"), 0644); werr != nil {
			log.Printf("⚠️ init results %s: %v", resultsPath, werr)
		}
	}

	e.runLoop()
}

func (e *Engine) runLoop() {
	pollSec := e.Program.Loop.PollInterval
	if pollSec <= 0 {
		pollSec = 5
	}
	pollDelay := time.Duration(pollSec) * time.Second
	maxConcurrent := e.Program.Loop.MaxConcurrentTasks
	if maxConcurrent <= 0 {
		maxConcurrent = DefaultMaxConcurrentTasks
	}
	slots := make(chan struct{}, maxConcurrent)

	for {
		if atomic.LoadInt32(&e.shutdownFlag) == 1 {
			e.waitForActiveTasks()
			e.saveState()
			return
		}

		if e.Program.Loop.NeverStop {
			select {
			case slots <- struct{}{}:
			default:
				time.Sleep(pollDelay)
				continue
			}
		}

		// Try to find and execute a task
		task, err := e.findNextTask()
		if err != nil {
			if e.Program.Loop.NeverStop {
				<-slots
			}
			// No tasks found — ultra-quiet idle
			if e.idleCount%200 == 0 { // Heartbeat once every 200 cycles (~15-20 mins)
				log.Printf("💤 Standing by for tasks in %s/ (Ultra-Quiet Mode)", TasksDir)
			}
			e.idleCount++
			time.Sleep(pollDelay)
			continue
		}

		// Work found!
		e.idleCount = 0
		e.mu.Lock()
		e.State.Iteration++
		iteration := e.State.Iteration
		e.mu.Unlock()
		log.Printf("🔄 ─── Iteration %d ───", iteration)

		// Update metrics periodically during active periods
		if e.Program.Loop.MetricsEveryN > 0 && iteration%e.Program.Loop.MetricsEveryN == 0 {
			e.updateMetrics()
		}

		if !e.Program.Loop.NeverStop {
			e.executeTask(task)
			e.flushStateIfNeeded()
			e.writeHeartbeat(task.ID)
			break
		}

		// Run each task in its own goroutine so a long repeat loop never
		// starves other tasks or monitors, bounded by MaxConcurrentTasks.
		key := taskActiveKey(task.SourceFile, task.ID)
		e.mu.Lock()
		if e.activeTasks == nil {
			e.activeTasks = make(map[string]bool)
		}
		e.activeTasks[key] = true
		e.mu.Unlock()
		e.activeWG.Add(1)
		go func(t *Task, activeKey string) {
			defer e.activeWG.Done()
			defer func() { <-slots }()
			defer func() {
				e.mu.Lock()
				delete(e.activeTasks, activeKey)
				e.mu.Unlock()
			}()
			e.executeTask(t)
			e.flushStateIfNeeded()
			e.writeHeartbeat(t.ID)
		}(task, key)
	}

	e.waitForActiveTasks()
	e.saveState()
}

// Sub-agent mode: execute a single task, write result, exit
func (e *Engine) runSubAgentMode() {
	e.subAgent = true
	taskFile := ""
	taskID := ""
	resultFile := ""
	for i, arg := range os.Args {
		if arg == "--task" && i+1 < len(os.Args) {
			taskFile = os.Args[i+1]
		}
		if arg == "--task-id" && i+1 < len(os.Args) {
			taskID = os.Args[i+1]
		}
		if arg == "--result" && i+1 < len(os.Args) {
			resultFile = os.Args[i+1]
		}
	}
	if taskFile == "" || resultFile == "" {
		log.Fatalf("sub-agent requires --task and --result")
	}

	task, err := loadOneShotTask(taskFile, taskID)
	if err != nil {
		log.Fatalf("sub-agent: %v", err)
	}
	task.SourceFile = taskFile

	log.Printf("🔀 Sub-agent executing: %s", task.Name)
	e.executeTask(task)

	verdict := task.Status
	if verdict == "" {
		verdict = "failed"
	}
	result := map[string]interface{}{
		"task_id": task.ID,
		"status":  task.Status,
		"verdict": verdict,
	}
	resultJSON, err := json.MarshalIndent(result, "", "  ")
	if err != nil {
		log.Fatalf("sub-agent: marshal result: %v", err)
	}
	if err := os.MkdirAll(filepath.Dir(resultFile), 0755); err != nil {
		log.Fatalf("sub-agent: result dir: %v", err)
	}
	if err := writeFileAtomic(resultFile, resultJSON, 0600); err != nil {
		log.Fatalf("sub-agent: write result: %v", err)
	}
}

func isSubAgent() bool {
	for _, arg := range os.Args {
		if arg == "--sub-agent" {
			return true
		}
	}
	return false
}

func (e *Engine) resolveModelPath(requested string) string {
	// 1. Check if the exact requested path exists
	if _, err := os.Stat(requested); err == nil {
		return requested
	}

	// 2. Search common fallback locations for .cvimodel files
	searchDirs := []string{
		"/root/models_for_benchmark",
		"/root/models",
		filepath.Dir(requested),
		".",
	}

	// Priority Check for the known working model
	for _, dir := range searchDirs {
		p := filepath.Join(dir, "yolov8n_coco_320.cvimodel")
		if _, err := os.Stat(p); err == nil {
			log.Printf("🔎 Found fallback model (PRIORITY): %s", p)
			return p
		}
	}

	// General Glob fallback
	for _, dir := range searchDirs {
		matches, _ := filepath.Glob(filepath.Join(dir, "*.cvimodel"))
		if len(matches) > 0 {
			log.Printf("🔎 Found fallback model (GLOB): %s (Original: %s)", matches[0], requested)
			return matches[0]
		}
	}

	log.Printf("⚠️ Model Resolver failed to find any .cvimodel. Falling back to requested: %s", requested)
	return requested
}

// resolveBinaryPath searches for a binary in priority order: local root, standard bins, and PATH.
func (e *Engine) resolveBinaryPath(name string) string {
	exePath, _ := os.Executable()
	exeDir := filepath.Dir(exePath)

	priorities := []string{
		filepath.Join(exeDir, name),
		"/root/libs_patch/bin/" + name,
		"/root/" + name,
		"/usr/bin/" + name,
		"/usr/local/bin/" + name,
		"/mnt/system/usr/bin/" + name,
		"/opt/bin/" + name,
	}

	for _, p := range priorities {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}

	// Dynamic lookup in $PATH
	if p, err := exec.LookPath(name); err == nil {
		return p
	}

	return "" // Not found — callers must handle absence
}

// findIIODevice searches /sys/bus/iio/devices/ for a device matching the name (e.g., "adc")
func (e *Engine) findIIODevice(match string) string {
	base := "/sys/bus/iio/devices/"
	entries, err := os.ReadDir(base)
	if err != nil {
		return ""
	}

	for _, entry := range entries {
		namePath := filepath.Join(base, entry.Name(), "name")
		data, err := os.ReadFile(namePath)
		if err == nil && strings.Contains(strings.ToLower(string(data)), strings.ToLower(match)) {
			return filepath.Join(base, entry.Name())
		}
	}
	return ""
}

func runOneShotTask(e *Engine, taskPath string) int {
	task, err := loadOneShotTask(taskPath)
	if err != nil {
		log.Printf("⚠️ load one-shot task: %v", err)
		return 1
	}
	e.executeTask(task)
	e.saveState()
	if task.Status != "completed" {
		log.Printf("⚠️ one-shot task %s ended with status %s", task.ID, task.Status)
		return 1
	}
	return 0
}

func main() {
	if len(os.Args) >= 2 {
		switch os.Args[1] {
		case "--once":
			if len(os.Args) < 3 {
				log.Fatal("usage: nano-os-agent --once <task.yaml>")
			}
			ResetTaskStatuses = false
			if code := runOneShotTask(NewEngine(), os.Args[2]); code != 0 {
				os.Exit(code)
			}
			return
		case "--version":
			fmt.Printf("nano-os-agent %s build %s\n", AgentVersion, BuildTimestamp)
			return
		}
	}

	engine := NewEngine()
	log.Printf("═══ nano-os-agent v%s ═══", AgentVersion)
	engine.Run()
}
