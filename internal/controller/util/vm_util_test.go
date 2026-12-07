// SPDX-FileCopyrightText: The RamenDR authors
// SPDX-License-Identifier: Apache-2.0

package util_test

import (
	"context"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	virtv1 "kubevirt.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	"github.com/ramendr/ramen/internal/controller/util"
)

var _ = Describe("FindOwningVMForPVC", func() {
	const (
		namespace       = "vm-ns"
		pvcName         = "data-pvc"
		vmiUID          = "vmi-uid-1"
		vmUID           = "vm-uid-1"
		virtLauncherUID = "virt-launcher-uid-1"
	)

	var (
		pvc          *corev1.PersistentVolumeClaim
		vmi          *virtv1.VirtualMachineInstance
		vm           *virtv1.VirtualMachine
		virtLauncher *corev1.Pod
	)

	BeforeEach(func() {
		pvc = &corev1.PersistentVolumeClaim{
			ObjectMeta: metav1.ObjectMeta{Name: pvcName, Namespace: namespace},
		}

		vmi = &virtv1.VirtualMachineInstance{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "my-vm",
				Namespace: namespace,
				UID:       vmiUID,
				OwnerReferences: []metav1.OwnerReference{
					{Kind: util.KindVirtualMachine, APIVersion: util.KubeVirtAPIVersion, Name: "my-vm", UID: vmUID},
				},
			},
		}

		vm = &virtv1.VirtualMachine{
			ObjectMeta: metav1.ObjectMeta{Name: "my-vm", Namespace: namespace, UID: vmUID},
			Spec: virtv1.VirtualMachineSpec{
				Template: &virtv1.VirtualMachineInstanceTemplateSpec{
					Spec: virtv1.VirtualMachineInstanceSpec{
						Volumes: []virtv1.Volume{
							{
								Name: "hotplugged",
								VolumeSource: virtv1.VolumeSource{
									PersistentVolumeClaim: &virtv1.PersistentVolumeClaimVolumeSource{
										PersistentVolumeClaimVolumeSource: corev1.PersistentVolumeClaimVolumeSource{
											ClaimName: pvcName,
										},
									},
								},
							},
						},
					},
				},
			},
		}

		// virt-launcher-* pod, owned directly by the VMI. Mounts boot/DataVolume
		// PVCs directly, and is itself the owner of any hp-volume-* attachment
		// pod for volumes hotplugged onto this VMI.
		virtLauncher = &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "virt-launcher-my-vm-xyz",
				Namespace: namespace,
				UID:       virtLauncherUID,
				OwnerReferences: []metav1.OwnerReference{
					{Kind: util.KindVirtualMachineInstance, APIVersion: util.KubeVirtAPIVersion, Name: "my-vm", UID: vmiUID},
				},
			},
		}
	})

	podWithVolume := func(name string) *corev1.Pod {
		return &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: corev1.PodSpec{
				Volumes: []corev1.Volume{
					{
						Name: "hotplugged",
						VolumeSource: corev1.VolumeSource{
							PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: pvcName},
						},
					},
				},
			},
		}
	}

	// hpVolumePod mounts the PVC and is owned by the virt-launcher pod (Kind
	// Pod), not the VMI directly - this is how KubeVirt actually wires
	// hotplug attachment pods, one hop further up than virt-launcher itself.
	hpVolumePod := func(name string) *corev1.Pod {
		pod := podWithVolume(name)
		pod.OwnerReferences = []metav1.OwnerReference{
			{Kind: util.KindPod, APIVersion: util.CoreAPIVersion, Name: virtLauncher.Name, UID: virtLauncherUID},
		}

		return pod
	}

	// newFakeClient pre-seeds objects via WithObjects rather than Create():
	// the fake client's Create path runs them through structured-merge-diff
	// for managed-fields tracking, which panics on KubeVirt's API types.
	newFakeClient := func(objs ...client.Object) client.Client {
		scheme := runtime.NewScheme()
		Expect(corev1.AddToScheme(scheme)).To(Succeed())
		Expect(virtv1.AddToScheme(scheme)).To(Succeed())

		return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
	}

	It("resolves the VM through an hp-volume attachment pod owned by virt-launcher", func() {
		pod := hpVolumePod("hp-volume-abc123")
		fakeClient := newFakeClient(pod, virtLauncher, vmi, vm)

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).NotTo(BeNil())
		Expect(found.GetName()).To(Equal("my-vm"))
	})

	It("resolves the VM through a virt-launcher pod owned directly by the VMI", func() {
		pod := podWithVolume(virtLauncher.Name)
		pod.OwnerReferences = virtLauncher.OwnerReferences
		fakeClient := newFakeClient(pod, vmi, vm)

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).NotTo(BeNil())
	})

	It("returns nil without error when no pod mounts the PVC yet", func() {
		fakeClient := newFakeClient()

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).To(BeNil())
	})

	It("returns nil when the mounting pod isn't owned by a VirtualMachineInstance (or a pod owned by one)", func() {
		pod := podWithVolume("standalone-pod")
		fakeClient := newFakeClient(pod)

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).To(BeNil())
	})

	It("returns nil for an ephemeral hotplug not declared in vm.spec.template.spec.volumes", func() {
		vm.Spec.Template.Spec.Volumes = nil // VM no longer declares the PVC

		pod := hpVolumePod("hp-volume-abc123")
		fakeClient := newFakeClient(pod, virtLauncher, vmi, vm)

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).To(BeNil())
	})

	It("resolves a boot volume declared via a DataVolume of the same name", func() {
		vm.Spec.Template.Spec.Volumes = []virtv1.Volume{
			{
				Name: "boot",
				VolumeSource: virtv1.VolumeSource{
					DataVolume: &virtv1.DataVolumeSource{Name: pvcName},
				},
			},
		}

		pod := podWithVolume(virtLauncher.Name)
		pod.OwnerReferences = virtLauncher.OwnerReferences
		fakeClient := newFakeClient(pod, vmi, vm)

		found, err := util.FindOwningVMForPVC(context.TODO(), fakeClient, pvc, testLogger)
		Expect(err).NotTo(HaveOccurred())
		Expect(found).NotTo(BeNil())
	})
})

var _ = Describe("DeclaredPVCNames", func() {
	It("returns nil for a VM with no template", func() {
		vm := &virtv1.VirtualMachine{}
		Expect(util.DeclaredPVCNames(vm)).To(BeEmpty())
	})

	It("collects both PersistentVolumeClaim and DataVolume backed volume names", func() {
		vm := &virtv1.VirtualMachine{
			Spec: virtv1.VirtualMachineSpec{
				Template: &virtv1.VirtualMachineInstanceTemplateSpec{
					Spec: virtv1.VirtualMachineInstanceSpec{
						Volumes: []virtv1.Volume{
							{
								Name: "boot",
								VolumeSource: virtv1.VolumeSource{
									DataVolume: &virtv1.DataVolumeSource{Name: "boot-pvc"},
								},
							},
							{
								Name: "hotplugged",
								VolumeSource: virtv1.VolumeSource{
									PersistentVolumeClaim: &virtv1.PersistentVolumeClaimVolumeSource{
										PersistentVolumeClaimVolumeSource: corev1.PersistentVolumeClaimVolumeSource{
											ClaimName: "disk-custom",
										},
									},
								},
							},
							{
								Name:         "cloud-init",
								VolumeSource: virtv1.VolumeSource{CloudInitConfigDrive: &virtv1.CloudInitConfigDriveSource{}},
							},
						},
					},
				},
			},
		}

		Expect(util.DeclaredPVCNames(vm)).To(ConsistOf("boot-pvc", "disk-custom"))
	})
})
