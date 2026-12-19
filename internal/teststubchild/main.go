package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"time"
)

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	Method  string          `json:"method"`
	ID      json.RawMessage `json:"id,omitempty"`
	Params  json.RawMessage `json:"params,omitempty"`
}

func main() {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)

	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}

		var req rpcRequest
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			continue
		}
		if len(req.ID) == 0 {
			continue
		}

		var result any
		switch req.Method {
		case "tools/list":
			result = map[string]any{
				"tools": []map[string]any{
					{
						"name":        "echo",
						"description": "echoes the supplied arguments",
					},
					{
						"name":        "slow",
						"description": "answers after arguments.ms milliseconds (default 300, at most 10000)",
					},
					{
						"name":        "fail",
						"description": "answers with a JSON-RPC error",
					},
				},
			}
		case "tools/call":
			var call struct {
				Name      string `json:"name"`
				Arguments struct {
					Ms int `json:"ms"`
				} `json:"arguments"`
			}
			_ = json.Unmarshal(req.Params, &call)
			if call.Name == "fail" {
				reply(req.ID, nil, map[string]any{"code": -32000, "message": "stub child: fail tool"})
				continue
			}
			if call.Name == "slow" {
				ms := call.Arguments.Ms
				if ms <= 0 {
					ms = 300
				}
				time.Sleep(time.Duration(min(ms, 10000)) * time.Millisecond)
			}
			result = map[string]any{
				"content": []map[string]any{
					{
						"type": "text",
						"text": fmt.Sprintf("stub child handled %s", string(req.Params)),
					},
				},
			}
		default:
			result = map[string]any{
				"ok":     true,
				"method": req.Method,
			}
		}

		reply(req.ID, result, nil)
	}
}

// reply writes one JSON-RPC response: a result, or an error when errObj is set.
func reply(id json.RawMessage, result any, errObj map[string]any) {
	msg := map[string]any{"jsonrpc": "2.0", "id": id}
	if errObj != nil {
		msg["error"] = errObj
	} else {
		msg["result"] = result
	}
	payload, err := json.Marshal(msg)
	if err != nil {
		return
	}
	fmt.Fprintln(os.Stdout, string(payload))
}
