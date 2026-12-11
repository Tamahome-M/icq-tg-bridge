// Standalone Motorola V8 installation helper. Never opens NativeData or sends
// process signals; only the two explicitly requested boundaries are accessed.
#define _FILE_OFFSET_BITS 64
#include <sys/stat.h>
#include <sys/types.h>
#include <fcntl.h>
#include <dirent.h>
#include <unistd.h>
#include <cerrno>
#include <cstdlib>
#include <cstdio>
#include <string>
#include <vector>

namespace {
static const unsigned long registryLimit=1048576,iconLimit=65536,pathLimit=4000;
static std::string trim(const std::string &text) {
    size_t first=text.find_first_not_of(" \t\r\n"),last=text.find_last_not_of(" \t\r\n");
    return first==std::string::npos ? std::string() : text.substr(first,last-first+1);
}
static bool normalize(const std::string &source,std::string &out) {
    out.clear();
    if(source.empty() || source[0]!='/' || source.size()>pathLimit) return false;
    for(size_t i=0;i<source.size();++i) {
        unsigned char ch=static_cast<unsigned char>(source[i]);
        if(ch<32 || ch==127) return false;
    }
    size_t start=1;
    while(start<=source.size()) {
        size_t end=source.find('/',start);
        std::string part=source.substr(start,end==std::string::npos?end:end-start);
        if(part=="..") return false;
        if(!part.empty() && part!=".") out+="/"+part;
        if(end==std::string::npos) break;
        start=end+1;
    }
    if(out.empty()) out="/";
    return true;
}
static std::string child(const std::string &directory,const char *name) {
    return directory+(directory=="/"?"":"/")+name;
}
static bool regularRead(const std::string &path,std::string &text,unsigned long limit,struct stat *identity=0) {
    text.clear();
    int fd=open(path.c_str(),O_RDONLY|O_NONBLOCK|O_NOFOLLOW);
    if(fd<0) return false;
    struct stat info;
    bool ok=!fstat(fd,&info) && S_ISREG(info.st_mode) && info.st_nlink==1 &&
        info.st_size>=0 && static_cast<unsigned long long>(info.st_size)<=limit;
    char buffer[4096];
    while(ok) {
        ssize_t size=read(fd,buffer,sizeof(buffer));
        if(size<0 && errno==EINTR) continue;
        if(size<0) {ok=false;break;}
        if(!size) break;
        if(static_cast<unsigned long>(size)>limit-text.size()) {ok=false;break;}
        text.append(buffer,size);
    }
    if(close(fd)) ok=false;
    if(!ok) text.clear();else if(identity) *identity=info;
    return ok;
}
static bool safeAppDirectory(const std::string &path,bool allowMissing) {
    struct stat info;
    if(lstat(path.c_str(),&info)) return allowMissing && errno==ENOENT;
    return S_ISDIR(info.st_mode);
}
// 0: unrelated group, 1: matched, -1: ambiguous target identity.
static int repairGroup(const std::string &group,const std::string &appdir,std::string &output) {
    std::string name,directory,exec,kept,line;
    unsigned int names=0,directories=0,execs=0;
    bool header=false,targetMentioned=false;
    size_t position=0;
    while(position<group.size()) {
        size_t start=position,end=group.find('\n',position);
        position=end==std::string::npos ? group.size() : end+1;
        std::string raw=group.substr(start,position-start),clean=trim(raw);
        if(!header && !clean.empty() && clean[0]=='[' && clean.size()>2 && clean[clean.size()-1]==']') header=true;
        size_t equal=clean.find('=');
        std::string key=equal==std::string::npos ? "" : trim(clean.substr(0,equal));
        std::string value=equal==std::string::npos ? "" : trim(clean.substr(equal+1));
        if(key=="Name") {name=value;++names;if(value=="TeleMotoMax Native")targetMentioned=true;}
        if(key=="Directory") {
            directory=value;++directories;std::string normalized;
            if(normalize(value,normalized) && normalized==appdir)targetMentioned=true;
        }
        if(key=="Exec") {exec=value;++execs;}
        if(key!="Icon" && key!="BigIcon" && key!="AniIcon" && key!="Attribute") kept+=raw;
    }
    if(targetMentioned && (names>1 || directories>1 || execs>1)) return -1;
    std::string normalizedDirectory,normalizedExec;
    bool executable=exec=="telemotomax.lin" ||
        (normalize(exec,normalizedExec) && normalizedExec==child(appdir,"telemotomax.lin"));
    if(!header || names!=1 || directories!=1 || execs!=1 || name!="TeleMotoMax Native" ||
       !normalize(directory,normalizedDirectory) || normalizedDirectory!=appdir || !executable) {
        output+=group;return 0;
    }
    std::string newline=group.find("\r\n")!=std::string::npos ? "\r\n" : "\n";
    if(!kept.empty() && kept[kept.size()-1]!='\n') kept+=newline;
    output+=kept+"Attribute = 2"+newline+"Icon = icon.png"+newline+
        "BigIcon = icon.png"+newline+"AniIcon = icon.png"+newline;
    return 1;
}
static bool sameFile(const struct stat &a,const struct stat &b) {
    return a.st_dev==b.st_dev && a.st_ino==b.st_ino && a.st_uid==b.st_uid &&
        a.st_gid==b.st_gid && a.st_mode==b.st_mode && a.st_nlink==b.st_nlink;
}
static int repairMenu(const std::string &registrySource,const std::string &appSource) {
    std::string registry,appdir;
    if(!normalize(registrySource,registry) || !normalize(appSource,appdir) || !safeAppDirectory(appdir,false)) return 1;
    std::string icon;
    if(!regularRead(child(appdir,"icon.png"),icon,iconLimit) || icon.substr(0,8)!=std::string("\211PNG\r\n\032\n",8)) return 1;
    struct stat info;
    if(lstat(registry.c_str(),&info)) return errno==ENOENT ? 2 : 1;
    std::string input,output,group,line;
    if(!regularRead(registry,input,registryLimit,&info) || input.find('\0')!=std::string::npos) return 1;
    size_t position=0;bool found=false;
    while(position<input.size()) {
        size_t start=position,end=input.find('\n',position);
        position=end==std::string::npos ? input.size() : end+1;
        line=input.substr(start,position-start);
        std::string clean=trim(line);
        if(!clean.empty() && clean[0]=='[') {
            int state=repairGroup(group,appdir,output);
            if(state<0) return 1;
            found=found || state==1;group.clear();
        }
        group+=line;
    }
    int state=repairGroup(group,appdir,output);
    if(state<0) return 1;
    found=found || state==1;
    if(!found) return 2;
    if(output.size()>registryLimit) return 1;
    if(output==input) return 0;
    std::string pattern=registry+".tmm-XXXXXX";
    std::vector<char> temporary(pattern.begin(),pattern.end());temporary.push_back(0);
    int fd=mkstemp(&temporary[0]);
    if(fd<0) return 1;
    bool ok=fchown(fd,info.st_uid,info.st_gid)==0 && fchmod(fd,info.st_mode&0777)==0;
    size_t written=0;
    while(ok && written<output.size()) {
        ssize_t size=write(fd,output.data()+written,output.size()-written);
        if(size<0 && errno==EINTR) continue;
        if(size<=0) ok=false;else written+=size;
    }
    if(ok) ok=fsync(fd)==0;
    if(close(fd)) ok=false;
    std::string check;struct stat current;
    if(ok) ok=regularRead(registry,check,registryLimit,&current) && check==input && sameFile(info,current);
    if(ok) ok=rename(&temporary[0],registry.c_str())==0;
    if(!ok) unlink(&temporary[0]);
    return ok ? 0 : 1;
}
static bool numeric(const char *name) {
    if(!*name) return false;
    for(;*name;++name) if(*name<'0' || *name>'9') return false;
    return true;
}
static int checkIdle(const std::string &appSource,const std::string &procSource) {
    std::string appdir,proc;
    if(!normalize(appSource,appdir) || !normalize(procSource,proc) ||
       !safeAppDirectory(appdir,true) || !safeAppDirectory(proc,false)) return 1;
    std::string executable=child(appdir,"telemotomax-native");
    struct stat target;
    bool haveTarget=lstat(executable.c_str(),&target)==0;
    if(!haveTarget && errno!=ENOENT) return 1;
    if(haveTarget && !S_ISREG(target.st_mode)) return 1;
    DIR *directory=opendir(proc.c_str());
    if(!directory) return 1;
    bool idle=true;
    for(;;) {
        errno=0;struct dirent *entry=readdir(directory);
        if(!entry) {if(errno)idle=false;break;}
        if(!numeric(entry->d_name)) continue;
        std::string link=child(child(proc,entry->d_name),"exe");
        char buffer[4096];ssize_t length=readlink(link.c_str(),buffer,sizeof(buffer));
        if(length<0) {if(errno==ENOENT)continue;idle=false;break;}
        if(length==static_cast<ssize_t>(sizeof(buffer))) {idle=false;break;}
        std::string destination(buffer,length);
        if(destination==executable || destination==executable+" (deleted)") {idle=false;break;}
        if(haveTarget) {
            struct stat running;
            if(stat(link.c_str(),&running)) {if(errno==ENOENT)continue;idle=false;break;}
            if(running.st_dev==target.st_dev && running.st_ino==target.st_ino) {idle=false;break;}
        }
    }
    if(closedir(directory)) idle=false;
    return idle ? 0 : 1;
}
}
int main(int argc,char **argv) {
    if(argc!=4) return 1;
    std::string operation(argv[1]);
    if(operation=="--repair-menu") return repairMenu(argv[2],argv[3]);
    if(operation=="--check-idle") return checkIdle(argv[2],argv[3]);
    return 1;
}
