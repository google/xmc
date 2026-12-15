// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package k8sclient

import (
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	structpb "google.golang.org/protobuf/types/known/structpb"
	jobsetv1alpha2 "sigs.k8s.io/jobset/api/jobset/v1alpha2"

	esspb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/prototest"
)

// trialParameters returns the parameters of a trial with an integral, a fractional and a string value.
func trialParameters() *structpb.Struct {
	return &structpb.Struct{Fields: map[string]*structpb.Value{
		"max_len": structpb.NewNumberValue(1024),
		"lr":      structpb.NewNumberValue(0.0003),
		"opt":     structpb.NewStringValue("adam"),
	}}
}

// trialSpec returns a CPU container spec with argsList.
func trialSpec(argsList ...string) *esspb.ExecutableSpec {
	return &esspb.ExecutableSpec{
		DockerImage: "image",
		Resources: &esspb.ResourceSet{Resources: &esspb.ResourceSet_CpuResources{
			CpuResources: &esspb.CpuResources{CpuMillicores: 100, MemoryBytes: 1 << 20},
		}},
		ArgsList: argsList,
	}
}

// containerArgs returns the arguments of every container by name.
func containerArgs(replicatedJobs []jobsetv1alpha2.ReplicatedJob) map[string][]string {
	args := make(map[string][]string)
	for i := range replicatedJobs {
		for _, c := range podContainers(&replicatedJobs[i]) {
			args[c.Name] = c.Args
		}
	}
	return args
}

func TestConstructJobSet_TrialParameters(t *testing.T) {
	tests := []struct {
		name    string
		modify  func(wu *esspb.WorkUnit)
		want    map[string][]string
		wantErr bool
		// wantErrText is a substring of the expected error, when an error is expected.
		wantErrText string
		// wantKeptArg is the first args_list entry the work unit must keep, when set.
		wantKeptArg string
	}{
		{
			name: "no parameters leaves args unchanged",
			modify: func(wu *esspb.WorkUnit) {
				wu.Parameters = nil
				wu.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{"--lr=${trial.lr}"}
			},
			want: map[string][]string{"job1": {"--lr=${trial.lr}"}},
		},
		{
			name: "single job without placeholders appends sorted flags to primary container",
			modify: func(wu *esspb.WorkUnit) {
				job := wu.Executable.GetJobset().Jobs[0]
				job.Spec.ArgsList = []string{"train", "--steps=10"}
				job.Sidecars = []*esspb.ExecutableSpec{trialSpec("--sidecar")}
			},
			want: map[string][]string{
				"job1":           {"train", "--steps=10", "--lr=0.0003", "--max_len=1024", "--opt=adam"},
				"job1-sidecar-0": {"--sidecar"},
			},
		},
		{
			name: "placeholders are substituted in every container of every job",
			modify: func(wu *esspb.WorkUnit) {
				jobs := wu.Executable.GetJobset().Jobs
				jobs[0].Spec.ArgsList = []string{"--learning_rate=${trial.lr}", "--max_response_length=${trial.max_len}"}
				jobs[0].InitContainers = []*esspb.ExecutableSpec{trialSpec("--opt=${trial.opt}", "${HOME}")}
				jobs = append(jobs, &esspb.KubernetesJob{
					Name:     "rollout",
					Replicas: 1,
					Spec:     trialSpec("--max_model_len=${trial.max_len}", "--plain"),
					Sidecars: []*esspb.ExecutableSpec{trialSpec("--lr=${trial.lr}")},
				})
				wu.Executable.GetJobset().Jobs = jobs
			},
			want: map[string][]string{
				"job1":              {"--learning_rate=0.0003", "--max_response_length=1024"},
				"job1-init-0":       {"--opt=adam", "${HOME}"},
				"rollout":           {"--max_model_len=1024", "--plain"},
				"rollout-sidecar-0": {"--lr=0.0003"},
			},
			wantKeptArg: "--learning_rate=${trial.lr}",
		},
		{
			name: "multi-job without placeholders fails",
			modify: func(wu *esspb.WorkUnit) {
				jobs := wu.Executable.GetJobset().Jobs
				wu.Executable.GetJobset().Jobs = append(jobs, &esspb.KubernetesJob{Name: "rollout", Replicas: 1, Spec: trialSpec()})
			},
			wantErr:     true,
			wantErrText: "trial work unit with 2 jobs has no ${trial.<id>} placeholders",
		},
		{
			name: "unknown placeholder fails",
			modify: func(wu *esspb.WorkUnit) {
				wu.Executable.GetJobset().Jobs[0].Spec.ArgsList = []string{"--x=${trial.missing}"}
			},
			wantErr:     true,
			wantErrText: `container "job1" argument 0: placeholder ${trial.missing} references an unknown trial parameter`,
		},
		{
			name: "unsupported value kind fails",
			modify: func(wu *esspb.WorkUnit) {
				wu.Parameters.Fields["lr"] = structpb.NewNullValue()
			},
			wantErr:     true,
			wantErrText: `trial parameter "lr": unsupported parameter value kind`,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx, client, _ := setupTestClient(true /* createNewNamespaces */, &alwaysPassingPreconditionsValidator{})
			workUnit := prototest.Modify(baseCPUWorkUnit, func(wu *esspb.WorkUnit) {
				wu.TrialId = "1"
				wu.Parameters = trialParameters()
				tt.modify(wu)
			})
			got, err := client.constructJobSet(ctx, workUnit, testTarget, "test-author", testNamespace, testTime, Priorities{})
			if tt.wantErr {
				if err == nil {
					t.Fatal("constructJobSet() error = nil, want error")
				}
				if !strings.Contains(err.Error(), tt.wantErrText) {
					t.Errorf("constructJobSet() error = %q, want it to contain %q", err, tt.wantErrText)
				}
				return
			}
			if err != nil {
				t.Fatalf("constructJobSet() unexpected error: %v", err)
			}
			if diff := cmp.Diff(tt.want, containerArgs(got.Spec.ReplicatedJobs)); diff != "" {
				t.Errorf("container args mismatch (-want +got):\n%s", diff)
			}
			if got := workUnit.GetExecutable().GetJobset().GetJobs()[0].GetSpec().GetArgsList(); tt.wantKeptArg != "" && got[0] != tt.wantKeptArg {
				t.Errorf("work unit args_list = %v, want the template kept", got)
			}
		})
	}
}
