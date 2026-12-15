// Windows Job Object confines only the processes launched by this supervisor.
// No inherited job handle, no breakaway flags, no process-name based termination.
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public sealed class DvpOwnedJob : IDisposable {
    [StructLayout(LayoutKind.Sequential)] struct BasicLimit { public long a,b; public uint flags; public UIntPtr min,max; public uint active; public UIntPtr affinity; public uint priority,scheduling; }
    [StructLayout(LayoutKind.Sequential)] struct Io { public ulong a,b,c,d,e,f; }
    [StructLayout(LayoutKind.Sequential)] struct Extended { public BasicLimit basic; public Io io; public UIntPtr a,b,c,d; }
    [StructLayout(LayoutKind.Sequential)] struct Accounting { public long a,b,c,d; public uint faults,total,active,terminated; }
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] struct Startup { public int cb; public string reserved,desktop,title; public uint x,y,xSize,ySize,xChars,yChars,fill,flags; public ushort show,reserved2; public IntPtr ptr,input,output,error; }
    [StructLayout(LayoutKind.Sequential)] struct ProcessInfo { public IntPtr process,thread; public uint pid,tid; }
    [DllImport("kernel32.dll",SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr attr,string name);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job,int type,ref Extended data,uint size);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool QueryInformationJobObject(IntPtr job,int type,out Accounting data,uint size,IntPtr ret);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job,IntPtr process);
    [DllImport("kernel32.dll",SetLastError=true,CharSet=CharSet.Unicode)] static extern bool CreateProcess(string app,StringBuilder cmd,IntPtr pa,IntPtr ta,bool inherit,uint flags,IntPtr env,string cwd,ref Startup startup,out ProcessInfo info);
    [DllImport("kernel32.dll",SetLastError=true)] static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool TerminateProcess(IntPtr process,uint code);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool TerminateJobObject(IntPtr job,uint code);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll",SetLastError=true)] static extern uint WaitForSingleObject(IntPtr handle,uint millis);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool GetExitCodeProcess(IntPtr handle,out uint code);
    IntPtr job,process;
    static void Check(bool ok) { if(!ok) throw new Win32Exception(Marshal.GetLastWin32Error()); }
    public DvpOwnedJob(string exe,string command,string cwd) {
        job=CreateJobObject(IntPtr.Zero,null); if(job==IntPtr.Zero) throw new Win32Exception();
        ProcessInfo pi = new ProcessInfo();
        try {
            Extended limit=new Extended(); limit.basic.flags=0x2000; // KILL_ON_JOB_CLOSE
            Check(SetInformationJobObject(job,9,ref limit,(uint)Marshal.SizeOf(typeof(Extended))));
            Startup si=new Startup(); si.cb=Marshal.SizeOf(typeof(Startup));
            // Start suspended so no descendant escapes before assignment. CREATE_NO_WINDOW.
            Check(CreateProcess(exe,new StringBuilder(command),IntPtr.Zero,IntPtr.Zero,false,0x08000004,IntPtr.Zero,cwd,ref si,out pi));
            process=pi.process;
            Check(AssignProcessToJobObject(job,process));
            Check(ResumeThread(pi.thread)!=0xffffffff);
        } catch { if(pi.process!=IntPtr.Zero) TerminateProcess(pi.process,1); Dispose(); throw; }
        finally { if(pi.thread!=IntPtr.Zero) CloseHandle(pi.thread); }
    }
    public bool Exited { get { uint result=WaitForSingleObject(process,0); if(result==0xffffffff) throw new Win32Exception(); return result==0; } }
    public uint ExitCode { get { uint code; Check(GetExitCodeProcess(process,out code)); return code; } }
    public uint Active { get { Accounting a; Check(QueryInformationJobObject(job,1,out a,(uint)Marshal.SizeOf(typeof(Accounting)),IntPtr.Zero)); return a.active; } }
    public void Terminate() { Check(TerminateJobObject(job,130)); }
    public void Dispose() { if(job!=IntPtr.Zero){CloseHandle(job);job=IntPtr.Zero;} if(process!=IntPtr.Zero){CloseHandle(process);process=IntPtr.Zero;} }
}
