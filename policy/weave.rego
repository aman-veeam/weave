# WEAVE policy decision, the Rego twin of weave/control/policy.py `_check_python`. Same checks in the same order,
# same rule ids; the first one that fails decides, and a call that fails none is allowed.
#
# Data (data.weave.*) is policy.toml as JSON, pushed by `python -m weave opa-sync` or on the first decision after the
# file changes. Input comes from Python, which does what needs the database or the OS: the kill flag, the cleaned
# path (null = it could leave the repository), the effective-level inputs, the cell's write scope for this agent, and
# Windows case folding (path and patterns arrive already lower-cased).
package weave.authz

import rego.v1

write_tools := {"write_file", "replace_in_file"}

# input.killed:   "" or the reason the kill switch is on
# input.ceiling:  the change's autonomy ceiling      input.cell_max: the cell's max_level
# input.has_path: the call had a path argument       input.path:     cleaned path, or null for scope.escape
# input.scope:    patterns this agent may write in this cell

default decision := {"allowed": false, "rule": "opa.no_data", "reason": "policy data has not been loaded into OPA"}

decision := d if {
	data.weave.agents
	d := verdict
}

verdict := {"allowed": false, "rule": "kill.switch", "reason": input.killed} if {
	input.killed != ""
} else := {"allowed": false, "rule": "tool.allowlist",
	"reason": sprintf("%s is not allowed to use %s", [input.agent, input.tool])} if {
	not tool_allowed
} else := {"allowed": false, "rule": "tool.unknown",
	"reason": sprintf("no autonomy level defined for %s", [input.tool])} if {
	not is_number(data.weave.autonomy[input.tool])
} else := {"allowed": false, "rule": "autonomy.ceiling",
	"reason": sprintf("%s needs L%d; %s runs at L%d for this change", [input.tool, need, input.agent, level])} if {
	need > level
} else := {"allowed": false, "rule": "scope.escape", "reason": "path must be relative and stay inside the repository"} if {
	input.has_path
	input.path == null
} else := {"allowed": false, "rule": "scope.deny", "reason": sprintf("%s is on the deny list", [input.path])} if {
	input.has_path
	matches(input.path, data.weave.paths.deny)
} else := {"allowed": false, "rule": "data.restricted",
	"reason": sprintf("%s is security-restricted and cannot go to an external model", [input.path])} if {
	input.has_path
	matches(input.path, data.weave.paths.restricted)
} else := {"allowed": false, "rule": "scope.write",
	"reason": sprintf("%s may only write %s in this cell", [input.agent, scope_text])} if {
	input.has_path
	input.tool in write_tools
	not matches(input.path, input.scope)
} else := {"allowed": false, "rule": "supply_chain.dependency",
	"reason": "dependency changes need Security Audit approval"} if {
	input.has_path
	input.tool in write_tools
	matches(input.path, data.weave.paths.dependency_files)
} else := {"allowed": true, "rule": "allow", "reason": sprintf("L%d <= L%d", [need, level])}

tool_allowed if input.tool in data.weave.agents[input.agent].tools

need := data.weave.autonomy[input.tool]

level := min([object.get(data.weave.agents[input.agent], "max_level", 0), input.ceiling, input.cell_max])

scope_text := "nothing" if {
	count(input.scope) == 0
} else := concat(", ", input.scope)

matches(path, patterns) if {
	some pattern in patterns
	some variant in variants(pattern)
	glob.match(literal_brackets(variant), ["/"], path)
}

# policy._glob_re treats "**/" as "any folders, or none", so "**/.env" matches ".env". glob.match needs the
# slash, so every combination of keeping or dropping each "**/" is tried ("a/**/b" also tries "a/b").
variants(pattern) := {v |
	parts := split(pattern, "**/")
	last := count(parts) - 1
	some mask in numbers.range(0, bits.lsh(1, last) - 1)
	v := concat("", [piece |
		some i, part in parts
		piece := concat("", [part, joiner(mask, i, last)])
	])
}

joiner(mask, i, last) := "**/" if {
	i < last
	bits.and(bits.rsh(mask, i), 1) == 1
} else := ""

# policy._glob_re takes "[", "{" and "\" literally; glob.match would read them as a class, an alternation and an escape.
literal_brackets(pattern) := replace(replace(replace(pattern, "\\", "\\\\"), "[", "\\["), "{", "\\{")
