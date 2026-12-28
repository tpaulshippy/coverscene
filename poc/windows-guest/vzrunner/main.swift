// vzrun — headless Windows 11 ARM64 boot via Virtualization.framework
//
// Terminal Swift program (no app bundle, no UTM). Build + sign (signing is
// REQUIRED on this SDK — see entitlements.plist / README):
//   swiftc -O -o vzrun main.swift -framework Virtualization
//   codesign --force --sign - --entitlement entitlements.plist vzrun
//
// Usage:
//   vzrun [<dataDir>] [<stateDir>]
//     dataDir  — dir containing Win11.iso, the blank .img boot disk,
//                usb.img (autounattend) and efi_vars.fd.
//                Default (relative to CWD): ../vz-bundle/Windows11VZ.utm/Data
//                Note: relative to vm-spike/windows/vzrunner/ that is
//                vm-spike/windows/vz-bundle/Windows11VZ.utm/Data.
//     stateDir — writable dir for machineIdentifier.data, mac.txt, serial.log.
//                Default (relative to CWD): ./state
//
// Built against the macOS 27.3 SDK (Xcode CLT / Xcode.app SDK MacOSX27.3).
// API-Fragile points are flagged "SDK:" inline — several names in the
// original task spec do not exist in this SDK; the actual header names
// (checked under $(xcrun --sdk macosx --show-sdk-path)/.../Virtualization.framework/Headers)
// are used instead:
//   * validate()        — synchronous throwing, NOT completion-handler.
//   * bootloader        — VZEFIBootLoader() + .variableStore = VZEFIVariableStore(url:)
//   * storage devices   — concrete subclasses (NVMe / USB mass storage / Virtio block);
//                         base classes VZStorageDeviceConfiguration etc. are abstract
//                         (init NS_UNAVAILABLE).
//   * entropy/network/serial/graphics — must use the VZVirtio* subclasses.
//   * keyboard          — VZUSBKeyboardConfiguration (not ...DeviceConfiguration)
//   * pointing device   — VZUSBScreenCoordinatePointingDeviceConfiguration
//   * serial port       — VZVirtioConsoleDeviceSerialPortConfiguration +
//                         VZFileHandleSerialPortAttachment(fileHandleForReading:fileHandleForWriting:)
//   * USB mass storage  — VZUSBMassStorageDeviceConfiguration(attachment:) exists
//                         (macOS 13+). Tried first in storageDevices; if validation
//                         rejects that placement we retry via a VZXHCIControllerConfiguration
//                         (macOS 15+ hot-plug route), then as a plain Virtio block device.
//                         The mode actually used is printed.
//   * entitlement       — unsigned/plain swiftc binary fails validate() with
//                         VZErrorDomain code=2 "The process doesn't have the
//                         'com.apple.security.virtualization' entitlement".
//                         Workaround used: codesign ad-hoc with entitlements.plist.
//   * queue affinity    — macOS 26/27 traps (SIGTRAP, dispatch_assert_queue) if
//                         VM properties are read or start() is called off vm.queue.
//                         All VM access below is on vmQueue; start uses
//                         start(options:completionHandler:) inside vmQueue.async.
//
// Exit codes: 0 = clean stop, 1 = VM error/stop error, 2 = bad args/files,
//             3 = configuration failed validation in every USB mode,
//             4 = VM start failed.

import Foundation
import Virtualization
import Darwin

// MARK: - Logging (stdout, unbuffered, timestamped; never prints file contents)

setvbuf(stdout, nil, _IONBF, 0)

private let tsFormatter: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withFullDate, .withTime, .withInternetDateTime]
    return f
}()

func log(_ message: String) {
    print("[\(tsFormatter.string(from: Date()))] \(message)", terminator: "\n")
    fflush(stdout)
}

func logError(_ context: String, _ error: Error) {
    let ns = error as NSError
    log("\(context) FAILED: domain=\(ns.domain) code=\(ns.code) "
        + "localizedDescription=\(ns.localizedDescription)")
    if ns.localizedFailureReason != nil {
        log("  localizedFailureReason=\(ns.localizedFailureReason!)")
    }
    if ns.localizedRecoverySuggestion != nil {
        log("  localizedRecoverySuggestion=\(ns.localizedRecoverySuggestion!)")
    }
    // Include underlying error chain (VZ errors often wrap the real cause).
    var underlying = ns.userInfo[NSUnderlyingErrorKey] as? NSError
    var depth = 0
    while let u = underlying, depth < 5 {
        log("  underlying[\(depth)]: domain=\(u.domain) code=\(u.code) "
            + "localizedDescription=\(u.localizedDescription)")
        underlying = u.userInfo[NSUnderlyingErrorKey] as? NSError
        depth += 1
    }
}

// MARK: - Retained state (top-level code + closures need strong refs)

final class Box {
    var vm: VZVirtualMachine?
    var vmQueue: DispatchQueue?
    var delegate: VMDelegate?
    var serialHandle: FileHandle?
    var signalSources: [DispatchSourceSignal] = []
    var lastStateRaw: Int = -1
    var sawActiveState = false     // saw .starting/.running/... (i.e. not initial .stopped)
    var printedRunning = false
    var terminating = false
}

let box = Box()

func terminate(_ code: Int32, _ reason: String) {
    if box.terminating { return }
    box.terminating = true
    log(reason)
    fflush(stdout)
    exit(code)
}

// MARK: - VM delegate

final class VMDelegate: NSObject, VZVirtualMachineDelegate {
    // SDK: delegate has NO generic state-changed callback; state is polled
    // on the VM queue (see pollState). These three are the real hooks.
    // SDK: Swift name is guestDidStop(_:) (ObjC guestDidStopVirtualMachine:).
    func guestDidStop(_ virtualMachine: VZVirtualMachine) {
        log("state: guestDidStopVirtualMachine (guest asked the VM to stop)")
        terminate(0, "STOPPED guestDidStopVirtualMachine")
    }

    func virtualMachine(_ virtualMachine: VZVirtualMachine, didStopWithError error: Error) {
        logError("delegate virtualMachine:didStopWithError", error)
        terminate(1, "ERROR didStopWithError")
    }

    func virtualMachine(_ virtualMachine: VZVirtualMachine,
                        networkDevice: VZNetworkDevice,
                        attachmentWasDisconnectedWithError error: Error) {
        logError("delegate networkDevice attachmentWasDisconnected", error)
        // Non-fatal by itself (can happen on guest reboot/reset); keep running.
    }
}

func stateName(_ s: VZVirtualMachine.State) -> String {
    switch s {
    case .stopped: return "stopped"
    case .starting: return "starting"
    case .running: return "running"
    case .paused: return "paused"
    case .pausing: return "pausing"
    case .resuming: return "resuming"
    case .stopping: return "stopping"
    case .saving: return "saving"
    case .restoring: return "restoring"
    case .error: return "error"
    @unknown default: return "unknown(\(s.rawValue))"
    }
}

// Poll vm.state on the VM's own serial queue (required on macOS 26+ SDK:
// VM properties/calls belong on vm.queue). Logs transitions; prints RUNNING once.
func pollState() {
    guard let queue = box.vmQueue, let vm = box.vm else { return }
    queue.asyncAfter(deadline: .now() + 2.0) {
        let s = vm.state
        if s.rawValue != box.lastStateRaw {
            let name = stateName(s)
            log("state: \(name) (rawValue=\(s.rawValue))")
            if s != .stopped {
                box.sawActiveState = true
            }
            if s == .running && !box.printedRunning {
                box.printedRunning = true
                log("RUNNING")
            }
            box.lastStateRaw = s.rawValue
            if s == .error {
                terminate(1, "ERROR state transitioned to .error")
            }
            if s == .stopped && box.sawActiveState {
                terminate(0, "STOPPED state transitioned to .stopped")
            }
        }
        pollState()
    }
}

// MARK: - Args

let args = Array(CommandLine.arguments.dropFirst())
let cwd = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)

func resolveDir(_ s: String) -> URL {
    let url = URL(fileURLWithPath: s, relativeTo: cwd)
    return url.standardizedFileURL
}

let dataDir = args.count >= 1 ? resolveDir(args[0])
                             : resolveDir("../vz-bundle/Windows11VZ.utm/Data")
let stateDir = args.count >= 2 ? resolveDir(args[1]) : resolveDir("./state")

log("vzrun starting (pid=\(ProcessInfo.processInfo.processIdentifier))")
log("dataDir=\(dataDir.path)")
log("stateDir=\(stateDir.path)")
log("VZVirtualMachine.isSupported=\(VZVirtualMachine.isSupported)")

// MARK: - State dir + input files

let fm = FileManager.default
do {
    try fm.createDirectory(at: stateDir, withIntermediateDirectories: true)
} catch {
    logError("createDirectory(stateDir)", error)
    exit(2)
}

func requireFile(_ url: URL, _ label: String) -> Bool {
    if fm.fileExists(atPath: url.path) {
        log("found \(label): \(url.path)")
        return true
    }
    log("ERROR missing \(label): \(url.path)")
    return false
}

let isoURL = dataDir.appendingPathComponent("Win11.iso")
let usbURL = dataDir.appendingPathComponent("usb.img")
let efiURL = dataDir.appendingPathComponent("efi_vars.fd")

// Boot disk: known bundle name first, else first *.img that is not usb.img.
let knownDiskName = "EC7D1E45-2089-4D1B-9FD3-AC66F4D79107.img"
var diskURL = dataDir.appendingPathComponent(knownDiskName)
if !fm.fileExists(atPath: diskURL.path) {
    let candidates = ((try? fm.contentsOfDirectory(atPath: dataDir.path)) ?? [])
        .filter { $0.hasSuffix(".img") && $0 != "usb.img" }
        .sorted()
    if let first = candidates.first {
        diskURL = dataDir.appendingPathComponent(first)
        log("boot disk: using discovered \(first) (known name \(knownDiskName) absent)")
    }
}

var ok = true
ok = requireFile(isoURL, "install ISO") && ok
ok = requireFile(diskURL, "boot disk .img") && ok
ok = requireFile(usbURL, "usb.img (autounattend)") && ok
if !fm.fileExists(atPath: efiURL.path) {
    // SDK: header documents creating via initCreatingVariableStoreAtURL:options:error:
    // Swift import is throwing init(creatingVariableStoreAt:options:). Create it
    // (mirrors the earlier bundle-build snippet; only if missing).
    log("efi_vars.fd missing; creating new variable store at \(efiURL.path)")
    do {
        _ = try VZEFIVariableStore(creatingVariableStoreAt: efiURL, options: [])
        ok = requireFile(efiURL, "efi_vars.fd (just created)") && ok
    } catch {
        logError("VZEFIVariableStore(creatingVariableStoreAt:)", error)
        ok = false
    }
} else {
    log("found efi_vars.fd: \(efiURL.path)")
}
guard ok else {
    log("ERROR required input file(s) missing; aborting")
    exit(2)
}

// MARK: - Serial log (create/truncate)

let serialURL = stateDir.appendingPathComponent("serial.log")
do {
    if fm.fileExists(atPath: serialURL.path) {
        try fm.removeItem(at: serialURL)
    }
    guard fm.createFile(atPath: serialURL.path, contents: nil) else {
        throw NSError(domain: "vzrun", code: 20,
                      userInfo: [NSLocalizedDescriptionKey: "createFile failed for \(serialURL.path)"])
    }
    let handle = try FileHandle(forWritingTo: serialURL)
    try handle.seekToEnd()
    box.serialHandle = handle
    log("serial: output -> \(serialURL.path) (created/truncated)")
} catch {
    logError("serial log setup", error)
    exit(2)
}

// MARK: - Platform / machine identifier (persisted)

let machineIDURL = stateDir.appendingPathComponent("machineIdentifier.data")
let platform = VZGenericPlatformConfiguration()
if fm.fileExists(atPath: machineIDURL.path) {
    do {
        let data = try Data(contentsOf: machineIDURL)
        guard let id = VZGenericMachineIdentifier(dataRepresentation: data) else {
            log("ERROR machineIdentifier.data at \(machineIDURL.path) is invalid (\(data.count) bytes)")
            exit(2)
        }
        platform.machineIdentifier = id
        log("machineIdentifier: loaded from \(machineIDURL.path) (\(data.count) bytes)")
    } catch {
        logError("load machineIdentifier", error)
        exit(2)
    }
} else {
    let id = VZGenericMachineIdentifier()
    platform.machineIdentifier = id
    do {
        try id.dataRepresentation.write(to: machineIDURL, options: [.atomic])
        log("machineIdentifier: generated new, persisted to \(machineIDURL.path) (\(id.dataRepresentation.count) bytes)")
    } catch {
        logError("persist machineIdentifier", error)
        exit(2)
    }
}

// MARK: - Network MAC (persisted in mac.txt so ARP/IP stays matchable across restarts)

let macURL = stateDir.appendingPathComponent("mac.txt")
let network = VZVirtioNetworkDeviceConfiguration()   // SDK: concrete subclass required
network.attachment = VZNATNetworkDeviceAttachment()
var macString = ""
if fm.fileExists(atPath: macURL.path),
   let saved = try? String(contentsOf: macURL, encoding: .utf8),
   let parsed = VZMACAddress(string: saved.trimmingCharacters(in: .whitespacesAndNewlines)),
   !parsed.string.isEmpty {
    network.macAddress = parsed
    macString = parsed.string
    log("network: reusing MAC from mac.txt: \(macString)")
} else {
    let mac = VZMACAddress.randomLocallyAdministered()   // SDK Swift name (ObjC: +randomLocallyAdministeredAddress)
    network.macAddress = mac
    macString = mac.string
    do {
        try (macString + "\n").write(to: macURL, atomically: true, encoding: .utf8)
    } catch {
        logError("write mac.txt", error)
        exit(2)
    }
    log("network: generated MAC, wrote \(macURL.path): \(macString)")
}
log("MAC \(macString)")

// MARK: - Storage attachments (throwing init in this SDK)

func diskAttachment(_ url: URL, _ readOnly: Bool, _ label: String) -> VZDiskImageStorageDeviceAttachment {
    do {
        let a = try VZDiskImageStorageDeviceAttachment(url: url, readOnly: readOnly)
        log("storage attachment \(label): \(url.lastPathComponent) readOnly=\(readOnly)")
        return a
    } catch {
        logError("VZDiskImageStorageDeviceAttachment(\(label))", error)
        exit(2)
    }
}

let isoAttachment = diskAttachment(isoURL, true, "iso")
let diskAttachmentObj = diskAttachment(diskURL, false, "bootdisk")
let usbAttachment = diskAttachment(usbURL, true, "usb")

// MARK: - Build configuration (per USB mode) + validate, first success wins

enum USBMode: String {
    case usbMassStorageInStorageDevices = "usb-mass-storage(storageDevices)"
    case usbMassStorageViaXHCI = "usb-mass-storage(viaXHCIController)"
    case virtioBlockFallback = "virtio-block(fallback)"
}

func buildConfiguration(usbMode: USBMode) -> VZVirtualMachineConfiguration {
    let config = VZVirtualMachineConfiguration()
    config.platform = platform
    config.cpuCount = 4
    config.memorySize = 8 * 1024 * 1024 * 1024   // 8 GiB

    // SDK: VZEFIBootLoader() then assign variableStore (no init(variableStore:) in this SDK).
    let bootloader = VZEFIBootLoader()
    bootloader.variableStore = VZEFIVariableStore(url: efiURL)
    config.bootLoader = bootloader

    // ISO + boot disk as NVMe (matches the UTM bundle config.plist: Nvme=true, and
    // Windows 11 ARM64 Setup expects NVMe boot media). SDK: VZNVMExpressControllerDeviceConfiguration
    // is the concrete class (macOS 14+); base VZStorageDeviceConfiguration is abstract.
    var storage: [VZStorageDeviceConfiguration] = [
        VZNVMExpressControllerDeviceConfiguration(attachment: isoAttachment),
        VZNVMExpressControllerDeviceConfiguration(attachment: diskAttachmentObj),
    ]

    switch usbMode {
    case .usbMassStorageInStorageDevices:
        // Spec's first choice: USB mass-storage device placed in storageDevices.
        storage.append(VZUSBMassStorageDeviceConfiguration(attachment: usbAttachment))
    case .usbMassStorageViaXHCI:
        // macOS 15+ hot-plug route: device hangs off an explicit XHCI controller.
        let xhci = VZXHCIControllerConfiguration()
        xhci.usbDevices = [VZUSBMassStorageDeviceConfiguration(attachment: usbAttachment)]
        config.usbControllers = [xhci]
    case .virtioBlockFallback:
        storage.append(VZVirtioBlockDeviceConfiguration(attachment: usbAttachment))
    }
    config.storageDevices = storage

    config.networkDevices = [network]

    // SDK: entropy base class is abstract -> VZVirtioEntropyDeviceConfiguration.
    config.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]

    // Graphics: concrete subclass + one scanout. Headless, but Windows Boot
    // Manager/GOP needs a graphics device present.
    let graphics = VZVirtioGraphicsDeviceConfiguration()
    graphics.scanouts = [VZVirtioGraphicsScanoutConfiguration(widthInPixels: 1920, heightInPixels: 1200)]
    config.graphicsDevices = [graphics]

    // SDK names (spec's VZUSBKeyboardDeviceConfiguration / VZUSBPointerDeviceConfiguration
    // do not exist in this SDK): keyboards + pointingDevices arrays.
    config.keyboards = [VZUSBKeyboardConfiguration()]
    config.pointingDevices = [VZUSBScreenCoordinatePointingDeviceConfiguration()]

    // Serial -> file. No input handle (guest output only).
    let serial = VZVirtioConsoleDeviceSerialPortConfiguration()
    serial.attachment = VZFileHandleSerialPortAttachment(
        fileHandleForReading: nil,
        fileHandleForWriting: box.serialHandle)
    config.serialPorts = [serial]

    // No audio device (per spec).
    return config
}

var configuration: VZVirtualMachineConfiguration? = nil
var chosenMode: USBMode? = nil
for mode in [USBMode.usbMassStorageInStorageDevices, .usbMassStorageViaXHCI, .virtioBlockFallback] {
    log("validate: trying usb mode '\(mode.rawValue)' …")
    let candidate = buildConfiguration(usbMode: mode)
    do {
        // SDK: synchronous `validate() throws` (ObjC validateWithError:),
        // NOT the completion-handler form mentioned in the spec.
        try candidate.validate()
        log("validate: OK (usb mode '\(mode.rawValue)')")
        configuration = candidate
        chosenMode = mode
        break
    } catch {
        logError("validate (usb mode '\(mode.rawValue)')", error)
    }
}
guard let config = configuration, let mode = chosenMode else {
    log("ERROR validation failed in all USB modes; see errors above")
    exit(3)
}
log("validate: final OK, usb mode = \(mode.rawValue)")
log("config: cpu=4 memory=8589934592 (8 GiB) platform=VZGenericPlatformConfiguration bootloader=VZEFIBootLoader")

// MARK: - VM + delegate + signal handling

let vmQueue = DispatchQueue(label: "vzrunner.vm", qos: .userInitiated)
box.vmQueue = vmQueue
let vm = VZVirtualMachine(configuration: config, queue: vmQueue)
box.vm = vm
let delegate = VMDelegate()
box.delegate = delegate
vm.delegate = delegate
// SDK (macOS 26/27): VM properties MUST be accessed on vm.queue — reading
// vm.state/vm.canStart from the main thread traps in
// _dispatch_assert_queue_fail (observed SIGTRAP at -[VZVirtualMachine canStart]).
let (initialState, initialCanStart): (VZVirtualMachine.State, Bool) = vmQueue.sync {
    (vm.state, vm.canStart)
}
box.lastStateRaw = initialState.rawValue
log("vm: created, initial state=\(stateName(initialState)) canStart=\(initialCanStart)")

// SIGINT/SIGTERM -> stop() then exit(0) (with a hard-exit fallback after 5s).
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)   // required before DispatchSource signal handling
    let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    source.setEventHandler {
        log("signal: received sig=\(sig); stopping VM …")
        vmQueue.async {
            // SDK: stop(completionHandler:) (macOS 12+). Brief grace, then exit(0).
            vm.stop(completionHandler: { error in
                if let error = error {
                    logError("vm.stop completion", error)
                } else {
                    log("vm.stop completed cleanly")
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    terminate(0, "STOPPED via signal")
                }
            })
            DispatchQueue.main.asyncAfter(deadline: .now() + 5.0) {
                terminate(0, "STOPPED via signal (stop() grace timeout, forcing exit)")
            }
        }
    }
    source.resume()
    box.signalSources.append(source)
}
log("signal handlers installed (SIGINT/SIGTERM)")

// MARK: - Start + state polling

pollState()

// SDK (macOS 26/27): -[VZVirtualMachine _startInternal:] asserts vm.queue, and the
// Swift async `vm.start()` bridge calls it synchronously on the caller's thread —
// calling it from a bare Task traps (_dispatch_assert_queue_fail -> SIGTRAP, observed).
// Fix: invoke the completion-handler form start(options:completionHandler:) from
// inside vmQueue.async (not NS_REFINED_FOR_SWIFT, so callable from Swift).
log("start: requesting VM start (on vmQueue, completion-handler form) …")
vmQueue.async {
    vm.start(options: VZVirtualMachineStartOptions()) { error in
        if let error = error {
            logError("vm.start(options:completionHandler:)", error)
            terminate(4, "ERROR start failed")
        } else {
            log("start: completion OK (no error)")
            if vm.state == .running && !box.printedRunning {
                box.printedRunning = true
                log("RUNNING")
            }
        }
    }
}

log("main: entering dispatchMain() — send SIGINT/SIGTERM to stop cleanly")
dispatchMain()
